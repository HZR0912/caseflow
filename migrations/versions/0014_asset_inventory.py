"""Explicit external accounts, resource revisions and scoped inventory snapshots."""

from alembic import op

revision = "0014_asset_inventory"
down_revision = "0013_stage_gates"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE mockcorp_accounts (
          tenant text NOT NULL, system text NOT NULL, external_id text NOT NULL,
          department_id text NOT NULL, identity_user_id text, data jsonb NOT NULL,
          version bigint NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(tenant,system,external_id),
          CHECK(system IN ('identity','code','ticket','money'))
        );
        CREATE INDEX mockcorp_accounts_identity ON mockcorp_accounts(tenant,identity_user_id);
        CREATE TABLE asset_account_links (
          tenant text NOT NULL, system text NOT NULL, external_id text NOT NULL,
          person_id text NOT NULL, status text NOT NULL, version bigint NOT NULL,
          updated_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(tenant,system,external_id,person_id),
          FOREIGN KEY(tenant,system,external_id)
            REFERENCES mockcorp_accounts(tenant,system,external_id),
          FOREIGN KEY(tenant,person_id) REFERENCES org_members(tenant,id),
          CHECK(status IN ('confirmed','disputed','retired'))
        );
        CREATE TABLE mockcorp_asset_metadata (
          tenant text NOT NULL, system text NOT NULL, resource_type text NOT NULL,
          resource_id text NOT NULL, department_id text NOT NULL, data jsonb NOT NULL,
          version bigint NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(tenant,system,resource_type,resource_id)
        );
        CREATE TABLE asset_mapping_coverage (
          tenant text NOT NULL, person_id text NOT NULL, system text NOT NULL,
          status text NOT NULL CHECK(status IN ('confirmed_none','unknown')),
          version bigint NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(tenant,person_id,system),
          FOREIGN KEY(tenant,person_id) REFERENCES org_members(tenant,id),
          CHECK(system IN ('identity','code','ticket','money'))
        );
        CREATE TABLE mockcorp_resource_versions (
          tenant text NOT NULL, collection text NOT NULL, resource_id text NOT NULL,
          version bigint NOT NULL, deleted boolean NOT NULL DEFAULT false,
          PRIMARY KEY(tenant,collection,resource_id)
        );
        INSERT INTO mockcorp_resource_versions(tenant,collection,resource_id,version)
          SELECT m.tenant,c.key,r.key,1 FROM mockcorp_state m,
            LATERAL jsonb_each(m.state) c, LATERAL jsonb_each(
              CASE WHEN jsonb_typeof(c.value)='object' THEN c.value ELSE '{}'::jsonb END) r
          WHERE c.key IN ('users','mailboxes','repos','members','projects','tickets',
                          'orders','seats','refunds');
        CREATE FUNCTION record_mockcorp_resource_versions() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE c text; prior jsonb; following jsonb;
        BEGIN
          FOREACH c IN ARRAY ARRAY['users','mailboxes','repos','members','projects','tickets',
                                  'orders','seats','refunds'] LOOP
            prior := CASE WHEN TG_OP='INSERT' THEN '{}'::jsonb ELSE COALESCE(OLD.state->c,'{}') END;
            following := COALESCE(NEW.state->c,'{}');
            INSERT INTO mockcorp_resource_versions(tenant,collection,resource_id,version,deleted)
              SELECT NEW.tenant,c,COALESCE(a.key,b.key),1,b.key IS NULL
                FROM jsonb_each(prior) a FULL JOIN jsonb_each(following) b ON a.key=b.key
                WHERE a.value IS DISTINCT FROM b.value
              ON CONFLICT(tenant,collection,resource_id) DO UPDATE
                SET version=mockcorp_resource_versions.version+1,deleted=EXCLUDED.deleted;
          END LOOP;
          RETURN NEW;
        END $$;
        CREATE TRIGGER mockcorp_resource_revisions AFTER INSERT OR UPDATE OF state ON mockcorp_state
          FOR EACH ROW EXECUTE FUNCTION record_mockcorp_resource_versions();
        CREATE TABLE asset_inventory_snapshots (
          id uuid PRIMARY KEY, tenant text NOT NULL, actor text NOT NULL, person_id text NOT NULL,
          scope_digest text NOT NULL, scope jsonb NOT NULL, status text NOT NULL,
          result jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX asset_inventory_owner ON asset_inventory_snapshots(tenant,actor,created_at);
    """)


def downgrade():
    op.execute("""
        DROP TABLE asset_inventory_snapshots;
        DROP TRIGGER mockcorp_resource_revisions ON mockcorp_state;
        DROP FUNCTION record_mockcorp_resource_versions();
        DROP TABLE mockcorp_resource_versions;
        DROP TABLE asset_mapping_coverage;
        DROP TABLE mockcorp_asset_metadata;
        DROP TABLE asset_account_links;
        DROP TABLE mockcorp_accounts;
    """)
