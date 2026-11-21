"""Bounded D3 observation runs and durable conservative model budget reservations."""

from alembic import op

revision = "0033_assistant_runs"
down_revision = "0032_assistant_conversations"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE assistant_runs (
          session_id uuid NOT NULL REFERENCES memory_sessions(id), turn_key uuid NOT NULL,
          source_version bigint NOT NULL, input_hash text NOT NULL,
          status text NOT NULL CHECK(status IN ('running','completed','waiting','stale')),
          mode text NOT NULL, provider text, model text,
          lease_until timestamptz NOT NULL, payload text,
          model_calls integer NOT NULL DEFAULT 0, tool_calls integer NOT NULL DEFAULT 0,
          input_tokens bigint NOT NULL DEFAULT 0, output_tokens bigint NOT NULL DEFAULT 0,
          usage_known boolean NOT NULL DEFAULT true,
          reserved_usd numeric(18,8) NOT NULL DEFAULT 0,
          reported_cost_usd numeric(18,8) NOT NULL DEFAULT 0,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(session_id,turn_key),
          FOREIGN KEY(session_id,turn_key) REFERENCES assistant_turns(session_id,turn_key)
        );
        CREATE TABLE assistant_model_budgets (
          budget_id text PRIMARY KEY, cap_usd numeric(18,8) NOT NULL CHECK(cap_usd>0),
          reserved_usd numeric(18,8) NOT NULL DEFAULT 0 CHECK(reserved_usd>=0),
          created_at timestamptz NOT NULL DEFAULT now()
        );
    """)


def downgrade():
    op.execute("DROP TABLE assistant_runs")
    op.execute("DROP TABLE assistant_model_budgets")
