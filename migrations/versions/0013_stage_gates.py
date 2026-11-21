"""Versioned stage approvals, durable automation consent and business events."""

from alembic import op

revision = "0013_stage_gates"
down_revision = "0012_execution_authorizations"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE approval_requests ADD COLUMN workflow_version integer NOT NULL DEFAULT 1;
        ALTER TABLE approval_requests ADD COLUMN auto_intent jsonb;
        ALTER TABLE approval_requests ADD COLUMN current_gate text;
        ALTER TABLE approval_requests DROP CONSTRAINT ck_approval_status;
        ALTER TABLE approval_requests ADD CONSTRAINT ck_approval_status CHECK(status IN
          ('submitted','awaiting_approval','approved_ready','rejected','pending_assignment',
           'queued','running','succeeded','blocked','expired','cancelled'));
        CREATE TABLE approval_gates (
          request_id text NOT NULL REFERENCES approval_requests(id) ON DELETE CASCADE,
          gate_id text NOT NULL, tenant text NOT NULL, ordinal integer NOT NULL,
          contract jsonb NOT NULL, contract_digest text NOT NULL,
          status text NOT NULL DEFAULT 'pending', decision jsonb,
          credential text, issued_at timestamptz, expires_at timestamptz NOT NULL,
          revoked_at timestamptz,
          PRIMARY KEY(request_id,gate_id), UNIQUE(request_id,ordinal),
          CHECK(status IN
            ('pending','approved','running','completed','rejected','expired','blocked'))
        );
        CREATE TABLE workflow_events (
          id bigserial PRIMARY KEY, request_id text NOT NULL REFERENCES approval_requests(id)
            ON DELETE CASCADE, tenant text NOT NULL, event_key text NOT NULL,
          gate_id text, step_id text, actor text NOT NULL, status text NOT NULL,
          summary jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE(request_id,event_key)
        );
        CREATE INDEX workflow_events_request_cursor ON workflow_events(request_id,id);
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT 1 FROM approval_requests WHERE workflow_version=2) THEN
            RAISE EXCEPTION 'stage requests exist: downgrade requires explicit data archival';
          END IF;
        END $$;
        DROP TABLE workflow_events;
        DROP TABLE approval_gates;
        ALTER TABLE approval_requests DROP CONSTRAINT ck_approval_status;
        ALTER TABLE approval_requests ADD CONSTRAINT ck_approval_status CHECK(status IN
          ('submitted','awaiting_approval','approved_ready','rejected'));
        ALTER TABLE approval_requests DROP COLUMN current_gate;
        ALTER TABLE approval_requests DROP COLUMN auto_intent;
        ALTER TABLE approval_requests DROP COLUMN workflow_version;
    """)
