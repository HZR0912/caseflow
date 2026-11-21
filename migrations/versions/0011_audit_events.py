"""Append-only audit chain for approval lifecycle events.

新增表而不是改 `audit_log`：0001 里的旧表用 `tenants.id` UUID 外键，而当前身份
层（PolicySubject.tenant）是 `demo` 这样的文本租户，且旧表全仓库无人写入。
已发布的迁移不回改，这里按实际使用的租户键建一条新的、真正会被写的链。

链的语义与旧表注释一致：
- `prev_hash` 指向同租户上一条 `entry_hash`，首条为 NULL；
- `entry_hash = sha256(prev_hash || 规范化 payload)`；
- `(tenant, prev_hash)` 唯一（prev 非空）→ 数据库层禁止分叉；
- `entry_hash` 全局唯一 → 同一条记录无法重复插入。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0011_audit_events"
down_revision = "0010_reconciliation"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "audit_events",
        sa.Column("id", sa.BigInteger, autoincrement=True, primary_key=True),
        sa.Column("tenant", sa.Text, nullable=False),
        sa.Column("request_id", sa.String(36), nullable=True),
        sa.Column("actor", sa.String(128), nullable=False, comment="user:<id> / agent / system"),
        sa.Column(
            "action",
            sa.String(128),
            nullable=False,
            comment="approval.submit / approval.decide / execution.start",
        ),
        sa.Column("payload", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "prev_hash", sa.String(64), nullable=True, comment="上一条 entry_hash；首条为 NULL"
        ),
        sa.Column(
            "entry_hash",
            sa.String(64),
            nullable=False,
            comment="sha256(prev_hash || 规范化 payload)",
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_audit_events_tenant_created", "audit_events", ["tenant", "created_at"])
    op.create_index("ix_audit_events_request", "audit_events", ["request_id"])
    op.create_index("uq_audit_events_entry_hash", "audit_events", ["entry_hash"], unique=True)
    op.create_index(
        "uq_audit_events_prev_hash",
        "audit_events",
        ["tenant", "prev_hash"],
        unique=True,
        postgresql_where=sa.text("prev_hash IS NOT NULL"),
    )


def downgrade():
    op.drop_table("audit_events")
