"""Personnel intake, receiver acceptance and versioned expiry schedules."""

from alembic import op

revision = "0020_personnel_lifecycle"
down_revision = "0019_onboarding_business"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE personnel_requests (
          id text PRIMARY KEY,
          tenant text NOT NULL,
          requester text NOT NULL,
          person_id text NOT NULL,
          department_id text NOT NULL,
          mode text NOT NULL CHECK(mode IN ('offboarding','role_change','expiry')),
          version bigint NOT NULL DEFAULT 1,
          facts jsonb NOT NULL,
          hr_confirmation jsonb,
          preparation jsonb,
          status text NOT NULL DEFAULT 'waiting_hr',
          reason text,
          execution_id text REFERENCES approval_requests(id),
          due_at timestamptz NOT NULL DEFAULT now(),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          FOREIGN KEY(tenant,person_id) REFERENCES org_members(tenant,id),
          UNIQUE(tenant,requester,id)
        );
        CREATE INDEX personnel_requests_due ON personnel_requests(due_at,id)
          WHERE status IN ('queued','waiting_effective','preparing','pending_assignment');
        CREATE TABLE personnel_acceptances (
          request_id text NOT NULL REFERENCES personnel_requests(id),
          resource_key text NOT NULL,
          account_id text NOT NULL,
          person_id text NOT NULL,
          evidence jsonb NOT NULL,
          accepted_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(request_id,resource_key)
        );
        CREATE TABLE personnel_events (
          id bigserial PRIMARY KEY,
          request_id text NOT NULL REFERENCES personnel_requests(id),
          event_key text NOT NULL,
          actor text NOT NULL,
          status text NOT NULL,
          summary jsonb NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE(request_id,event_key)
        );
        ALTER TABLE onboarding_temporary_grants
          ADD COLUMN grant_version bigint NOT NULL DEFAULT 1,
          ADD COLUMN member_binding jsonb,
          ADD COLUMN expiry_authorization jsonb,
          ADD COLUMN expiry_request_id text REFERENCES personnel_requests(id);
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT 1 FROM personnel_requests) THEN
            RAISE EXCEPTION 'P6 data exists: archive explicitly before downgrade';
          END IF;
        END $$;
        ALTER TABLE onboarding_temporary_grants
          DROP COLUMN expiry_request_id, DROP COLUMN expiry_authorization,
          DROP COLUMN member_binding, DROP COLUMN grant_version;
        DROP TABLE personnel_events;
        DROP TABLE personnel_acceptances;
        DROP TABLE personnel_requests;
    """)
