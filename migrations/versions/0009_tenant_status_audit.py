"""Add tenant suspension audit history."""

import sqlalchemy as sa
from alembic import op

revision = "0009_tenant_status_audit"
down_revision = "0008_worker_heartbeat"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tenant_status_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(length=36),
            sa.ForeignKey("tenants.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("previous_status", sa.String(length=16), nullable=False),
        sa.Column("new_status", sa.String(length=16), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.String(length=256), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_tenant_status_events_tenant_changed_at",
        "tenant_status_events",
        ["tenant_id", "changed_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_tenant_status_events_tenant_changed_at",
        table_name="tenant_status_events",
    )
    op.drop_table("tenant_status_events")
