"""Preserve personnel references during the existing atomic directory replacement."""

from alembic import op

revision = "0022_personnel_directory_replace"
down_revision = "0021_bounded_role_change"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE personnel_requests
          ALTER CONSTRAINT personnel_requests_tenant_person_id_fkey
          DEFERRABLE INITIALLY DEFERRED;
    """)


def downgrade():
    op.execute("""
        ALTER TABLE personnel_requests
          ALTER CONSTRAINT personnel_requests_tenant_person_id_fkey
          NOT DEFERRABLE;
    """)
