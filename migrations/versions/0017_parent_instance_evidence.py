"""Receipt-bound parent instances; generations survive deletion/recreation."""

from alembic import op

revision = "0017_parent_instance_evidence"
down_revision = "0016_asset_effect_bindings"
branch_labels = None
depends_on = None


def revision_function(*, generations):
    columns = ",generation" if generations else ""
    values = ",1" if generations else ""
    update = (
        ",generation=mockcorp_resource_versions.generation + "
        "CASE WHEN mockcorp_resource_versions.deleted AND NOT EXCLUDED.deleted THEN 1 ELSE 0 END"
        if generations
        else ""
    )
    return f"""
        CREATE OR REPLACE FUNCTION record_mockcorp_resource_versions() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE c text; prior jsonb; following jsonb;
        BEGIN
          FOREACH c IN ARRAY ARRAY['users','mailboxes','repos','members','projects','tickets',
                                  'orders','seats','refunds'] LOOP
            prior := CASE WHEN TG_OP='INSERT' THEN '{{}}'::jsonb
                     ELSE COALESCE(OLD.state->c,'{{}}') END;
            following := COALESCE(NEW.state->c,'{{}}');
            INSERT INTO mockcorp_resource_versions
              (tenant,collection,resource_id,version,deleted{columns})
              SELECT NEW.tenant,c,COALESCE(a.key,b.key),1,b.key IS NULL{values}
                FROM jsonb_each(prior) a FULL JOIN jsonb_each(following) b ON a.key=b.key
                WHERE a.value IS DISTINCT FROM b.value
              ON CONFLICT(tenant,collection,resource_id) DO UPDATE
                SET version=mockcorp_resource_versions.version+1,deleted=EXCLUDED.deleted{update};
          END LOOP;
          RETURN NEW;
        END $$;
    """


def upgrade():
    op.execute(
        "ALTER TABLE mockcorp_resource_versions ADD COLUMN generation bigint NOT NULL "
        "DEFAULT 1 CHECK (generation > 0)"
    )
    op.execute("ALTER TABLE mockcorp_asset_effects ADD COLUMN parent_bindings jsonb")
    op.execute(revision_function(generations=True))


def downgrade():
    op.execute(revision_function(generations=False))
    op.execute("ALTER TABLE mockcorp_asset_effects DROP COLUMN parent_bindings")
    op.execute("ALTER TABLE mockcorp_resource_versions DROP COLUMN generation")
