"""Versioned HR onboarding facts and temporary access expiry records."""

from alembic import op

revision = "0019_onboarding_business"
down_revision = "0018_access_lifecycle"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE hr_personnel_records (
          tenant text NOT NULL,
          person_id text NOT NULL,
          display_name text NOT NULL,
          username text NOT NULL,
          job_role text NOT NULL,
          employment_start date NOT NULL,
          employment_end date NOT NULL,
          status text NOT NULL CHECK(status IN ('pending_confirmation','confirmed','inactive')),
          version bigint NOT NULL DEFAULT 1,
          confirmed_by text,
          confirmed_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(tenant,person_id),
          UNIQUE(tenant,username),
          FOREIGN KEY(tenant,person_id) REFERENCES org_members(tenant,id)
            DEFERRABLE INITIALLY DEFERRED,
          CHECK(employment_end >= employment_start),
          CHECK((status='confirmed') = (confirmed_by IS NOT NULL AND confirmed_at IS NOT NULL))
        );
        CREATE TABLE onboarding_templates (
          tenant text NOT NULL,
          department_id text NOT NULL,
          job_role text NOT NULL,
          repo_id text NOT NULL,
          project_id text NOT NULL,
          email_domain text NOT NULL,
          permission text NOT NULL CHECK(permission IN ('read','write')),
          version bigint NOT NULL DEFAULT 1,
          active boolean NOT NULL DEFAULT true,
          updated_by text NOT NULL,
          updated_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(tenant,department_id,job_role),
          FOREIGN KEY(tenant,department_id) REFERENCES org_departments(tenant,id)
            DEFERRABLE INITIALLY DEFERRED
        );
        CREATE TABLE onboarding_temporary_grants (
          id bigserial PRIMARY KEY,
          tenant text NOT NULL,
          request_id text NOT NULL REFERENCES approval_requests(id),
          person_id text NOT NULL,
          system text NOT NULL CHECK(system IN ('identity','code','ticket','money')),
          resource_id text NOT NULL,
          external_account_id text NOT NULL,
          operation text NOT NULL,
          step_id text NOT NULL,
          source_receipt_key text NOT NULL,
          authority_actor text NOT NULL,
          policy_version text NOT NULL,
          issued_at timestamptz NOT NULL,
          expires_at timestamptz NOT NULL,
          status text NOT NULL DEFAULT 'active' CHECK(status IN ('active','revoked','expired')),
          created_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE(request_id,step_id,source_receipt_key),
          FOREIGN KEY(tenant,person_id) REFERENCES org_members(tenant,id)
            DEFERRABLE INITIALLY DEFERRED,
          CHECK(expires_at > issued_at)
        );
        CREATE INDEX onboarding_temporary_grants_due
          ON onboarding_temporary_grants(expires_at,id) WHERE status='active';
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT 1 FROM onboarding_temporary_grants) OR
             EXISTS(SELECT 1 FROM hr_personnel_records) OR
             EXISTS(SELECT 1 FROM onboarding_templates) THEN
            RAISE EXCEPTION 'P5 onboarding data exists: archive explicitly before downgrade';
          END IF;
        END $$;
        DROP TABLE onboarding_temporary_grants;
        DROP TABLE onboarding_templates;
        DROP TABLE hr_personnel_records;
    """)
