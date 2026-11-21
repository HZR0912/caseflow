"""Durable P8 return-for-correction records, separate from rejection."""

from alembic import op

revision = "0031_workspace_corrections"
down_revision = "0030_p7_replay_hash"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE workspace_corrections (
          id text PRIMARY KEY, tenant text NOT NULL,
          source_kind text NOT NULL CHECK(source_kind IN ('approval','personnel')),
          source_id text NOT NULL, business_type text NOT NULL,
          requester text NOT NULL, actor text NOT NULL,
          operation_key text NOT NULL, input_hash text NOT NULL,
          reason text NOT NULL, fields jsonb NOT NULL,
          source_version text NOT NULL,
          result_id text, submitted_hash text,
          created_at timestamptz NOT NULL DEFAULT now(), submitted_at timestamptz,
          UNIQUE(tenant,source_kind,source_id),
          UNIQUE(tenant,actor,operation_key), UNIQUE(tenant,result_id),
          CHECK(result_id IS NULL OR result_id<>source_id)
        );
    """)


def downgrade():
    op.drop_table("workspace_corrections")
