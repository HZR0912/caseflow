"""Durable, receipt-linked role scope and recovery projection."""

from alembic import op

revision = "0023_personnel_role_scopes"
down_revision = "0022_personnel_directory_replace"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE org_systems ADD COLUMN is_default boolean NOT NULL DEFAULT true;
        ALTER TABLE org_systems DROP CONSTRAINT org_systems_pkey;
        ALTER TABLE org_systems ADD PRIMARY KEY(tenant,department_id,kind,resource_id);
        CREATE UNIQUE INDEX org_systems_one_default ON org_systems(tenant,department_id,kind)
          WHERE is_default;
        CREATE TABLE personnel_resource_scopes (
          tenant text NOT NULL, person_id text NOT NULL, system text NOT NULL,
          resource_id text NOT NULL, department_id text NOT NULL,
          generation bigint NOT NULL,
          source_request_id text NOT NULL REFERENCES approval_requests(id),
          created_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(tenant,person_id,system,resource_id),
          FOREIGN KEY(tenant,person_id) REFERENCES org_members(tenant,id)
            DEFERRABLE INITIALLY DEFERRED
        );
        CREATE TABLE personnel_recoveries (
          personnel_id text PRIMARY KEY REFERENCES personnel_requests(id),
          source_request_id text NOT NULL REFERENCES approval_requests(id),
          execution_id text REFERENCES approval_requests(id),
          requested_by text NOT NULL, status text NOT NULL,
          reason text, updated_at timestamptz NOT NULL DEFAULT now()
        );
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT 1 FROM personnel_resource_scopes) OR
             EXISTS(SELECT 1 FROM personnel_recoveries) THEN
            RAISE EXCEPTION 'P6 role data exists: archive explicitly before downgrade';
          END IF;
        END $$;
        DROP TABLE personnel_recoveries;
        DROP TABLE personnel_resource_scopes;
        DROP INDEX org_systems_one_default;
        ALTER TABLE org_systems DROP CONSTRAINT org_systems_pkey;
        ALTER TABLE org_systems DROP COLUMN is_default;
        ALTER TABLE org_systems ADD PRIMARY KEY(tenant,department_id,kind);
    """)
