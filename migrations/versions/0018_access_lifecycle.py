"""Trusted lifecycle cases and a supplier-local grant fence (not a global transaction)."""

from alembic import op

revision = "0018_access_lifecycle"
down_revision = "0017_parent_instance_evidence"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE access_lifecycle_cases (
          id text PRIMARY KEY, tenant text NOT NULL, subject_id text NOT NULL,
          version bigint NOT NULL DEFAULT 1, authority text NOT NULL,
          facts jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE TABLE access_lifecycle_fences (
          tenant text NOT NULL, subject_id text NOT NULL, version bigint NOT NULL DEFAULT 1,
          request_id text NOT NULL REFERENCES approval_requests(id), case_id text NOT NULL
            REFERENCES access_lifecycle_cases(id), user_ids text[] NOT NULL,
          active boolean NOT NULL DEFAULT true, PRIMARY KEY(tenant,subject_id)
        );
        CREATE FUNCTION guard_lifecycle_grants() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE fence record; c text; item record; prior jsonb; uid text;
        BEGIN
          FOR fence IN SELECT * FROM access_lifecycle_fences WHERE tenant=NEW.tenant AND active
          LOOP
            IF current_setting('caseflow.lifecycle_restore',true)=fence.request_id THEN
              CONTINUE;
            END IF;
            FOREACH c IN ARRAY ARRAY['users','mailboxes','members','seats','tickets'] LOOP
              FOR item IN SELECT key,value FROM jsonb_each(COALESCE(NEW.state->c,'{}')) LOOP
                uid := CASE WHEN c='users' THEN item.key WHEN c='tickets'
                       THEN item.value->>'assignee_id' ELSE item.value->>'user_id' END;
                IF NOT uid=ANY(fence.user_ids) THEN CONTINUE; END IF;
                prior := OLD.state->c->item.key;
                IF (c IN ('users','mailboxes','seats') AND item.value->>'active'='true'
                    AND (prior IS NULL OR prior->>'active' IS DISTINCT FROM 'true'
                         OR prior->>'user_id' IS DISTINCT FROM item.value->>'user_id'))
                   OR (c='members' AND (prior IS NULL OR prior IS DISTINCT FROM item.value))
                   OR (c='tickets' AND item.value->>'status'='open' AND
                     (prior IS NULL OR prior->>'assignee_id' IS DISTINCT FROM uid
                      OR prior->>'status' IS DISTINCT FROM 'open')) THEN
                  RAISE EXCEPTION 'lifecycle_grant_fenced' USING ERRCODE='23514';
                END IF;
              END LOOP;
            END LOOP;
          END LOOP;
          RETURN NEW;
        END $$;
        CREATE TRIGGER lifecycle_grant_fence BEFORE UPDATE ON mockcorp_state
        FOR EACH ROW EXECUTE FUNCTION guard_lifecycle_grants();
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT 1 FROM access_lifecycle_cases) THEN
            RAISE EXCEPTION 'lifecycle cases exist: downgrade requires explicit data archival';
          END IF;
        END $$;
        DROP TRIGGER lifecycle_grant_fence ON mockcorp_state;
        DROP FUNCTION guard_lifecycle_grants();
        DROP TABLE access_lifecycle_fences;
        DROP TABLE access_lifecycle_cases;
    """)
