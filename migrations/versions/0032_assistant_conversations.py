"""D2 versioned conversations share memory session identity; immutable proposal history."""

from alembic import op

revision = "0032_assistant_conversations"
down_revision = "0031_workspace_corrections"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE memory_sessions ADD COLUMN kind text NOT NULL DEFAULT 'legacy_onboarding_v1'
          CHECK(kind IN ('legacy_onboarding_v1','business_conversation_v2'));
        ALTER TABLE memory_sessions ADD COLUMN business_type text;
        ALTER TABLE memory_sessions ADD COLUMN version bigint NOT NULL DEFAULT 0;
        ALTER TABLE memory_sessions ADD COLUMN event_cursor bigint NOT NULL DEFAULT 0;
        ALTER TABLE memory_sessions ADD COLUMN current_revision bigint;
        ALTER TABLE memory_sessions ADD COLUMN deleted_at timestamptz;
        ALTER TABLE memory_sessions ADD COLUMN creation_key text;
        ALTER TABLE memory_sessions ADD COLUMN scope_digest text;
        CREATE UNIQUE INDEX assistant_creation_key ON memory_sessions(tenant,owner_id,creation_key)
          WHERE kind='business_conversation_v2';
        CREATE TABLE assistant_turns (
          session_id uuid NOT NULL REFERENCES memory_sessions(id), turn_key uuid NOT NULL,
          input_hash text NOT NULL, version bigint NOT NULL, content text NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(session_id,turn_key),
          UNIQUE(session_id,version)
        );
        CREATE TABLE assistant_proposals (
          session_id uuid NOT NULL REFERENCES memory_sessions(id), revision bigint NOT NULL,
          proposal_key uuid NOT NULL, input_hash text NOT NULL, digest text NOT NULL,
          payload text NOT NULL, binding text NOT NULL, expires_at timestamptz NOT NULL,
          source_version bigint NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(session_id,revision), UNIQUE(session_id,proposal_key)
        );
        CREATE TABLE assistant_confirmations (
          id uuid PRIMARY KEY, session_id uuid NOT NULL REFERENCES memory_sessions(id),
          revision bigint NOT NULL, confirmation_key uuid NOT NULL, digest text NOT NULL,
          subject_digest text NOT NULL, expires_at timestamptz NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE(session_id,revision), UNIQUE(session_id,confirmation_key),
          FOREIGN KEY(session_id,revision) REFERENCES assistant_proposals(session_id,revision)
        );
        CREATE TABLE assistant_submissions (
          session_id uuid NOT NULL REFERENCES memory_sessions(id), business_key uuid NOT NULL,
          confirmation_id uuid NOT NULL UNIQUE,
          proposal_digest text NOT NULL,
          request_kind text NOT NULL CHECK(request_kind IN ('approval','personnel')),
          request_id text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(session_id,business_key), UNIQUE(request_kind,request_id)
        );
        CREATE TABLE assistant_events (
          session_id uuid NOT NULL REFERENCES memory_sessions(id), cursor bigint NOT NULL,
          kind text NOT NULL, data jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY(session_id,cursor)
        );
        CREATE FUNCTION assistant_proposal_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'assistant_proposal_immutable'; END $$;
        CREATE TRIGGER assistant_proposal_immutable BEFORE UPDATE ON assistant_proposals
          FOR EACH ROW EXECUTE FUNCTION assistant_proposal_immutable();
    """)


def downgrade():
    for table in (
        "assistant_events",
        "assistant_submissions",
        "assistant_confirmations",
        "assistant_proposals",
        "assistant_turns",
    ):
        op.execute(f"DROP TABLE {table}")
    op.execute("DROP FUNCTION assistant_proposal_immutable()")
    op.execute("DROP INDEX assistant_creation_key")
    for column in (
        "scope_digest",
        "creation_key",
        "deleted_at",
        "current_revision",
        "event_cursor",
        "version",
        "business_type",
        "kind",
    ):
        op.execute(f"ALTER TABLE memory_sessions DROP COLUMN {column}")
