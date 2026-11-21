"""Compare an absent member as JSON null in the exact role grant fence."""

from alembic import op

revision = "0024_bounded_member_creation"
down_revision = "0023_personnel_role_scopes"
branch_labels = None
depends_on = None

SQL = """
CREATE OR REPLACE FUNCTION guard_lifecycle_grants() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE fence record; c text; item record; prior jsonb; uid text; bounded jsonb;
BEGIN
  bounded := COALESCE(NULLIF(current_setting('caseflow.lifecycle_member',true),''),'{}')::jsonb;
  FOR fence IN SELECT * FROM access_lifecycle_fences WHERE tenant=NEW.tenant AND active LOOP
    IF current_setting('caseflow.lifecycle_restore',true)=fence.request_id THEN CONTINUE; END IF;
    FOREACH c IN ARRAY ARRAY['users','mailboxes','members','seats','tickets'] LOOP
      FOR item IN SELECT key,value FROM jsonb_each(COALESCE(NEW.state->c,'{}')) LOOP
        uid := CASE WHEN c='users' THEN item.key WHEN c='tickets'
               THEN item.value->>'assignee_id' ELSE item.value->>'user_id' END;
        IF NOT uid=ANY(fence.user_ids) THEN CONTINUE; END IF;
        prior := OLD.state->c->item.key;
        IF ((c IN ('users','mailboxes','seats') AND item.value->>'active'='true'
            AND (prior IS NULL OR prior->>'active' IS DISTINCT FROM 'true'
                 OR prior->>'user_id' IS DISTINCT FROM item.value->>'user_id'))
           OR (c='members' AND (prior IS NULL OR prior IS DISTINCT FROM item.value))
           OR (c='tickets' AND item.value->>'status'='open' AND
             (prior IS NULL OR prior->>'assignee_id' IS DISTINCT FROM uid
              OR prior->>'status' IS DISTINCT FROM 'open')))
           AND NOT COALESCE((c='members' AND bounded->>'request_id'=fence.request_id
             AND bounded->>'member_id'=item.key
             AND bounded->'before'=COALESCE(prior,'null'::jsonb)
             AND bounded->'after'=item.value),false) THEN
          RAISE EXCEPTION 'lifecycle_grant_fenced' USING ERRCODE='23514';
        END IF;
      END LOOP;
    END LOOP;
  END LOOP;
  RETURN NEW;
END $$;
"""


def upgrade():
    op.execute(SQL)


def downgrade():
    op.execute(SQL.replace("COALESCE(prior,'null'::jsonb)", "prior"))
