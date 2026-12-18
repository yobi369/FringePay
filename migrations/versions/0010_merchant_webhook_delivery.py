"""Add merchant webhook endpoints and durable delivery outbox."""

import sqlalchemy as sa
from alembic import op

revision = "0010_merchant_webhook_delivery"
down_revision = "0009_tenant_status_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "merchant_webhook_endpoints",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "tenant_id", sa.String(length=36),
            sa.ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column("url", sa.String(length=2048), nullable=False),
        sa.Column("secret_encrypted", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "tenant_id", "id", name="uq_webhook_endpoints_tenant_id"
        ),
    )
    op.create_index(
        "ix_merchant_webhook_endpoints_tenant_enabled",
        "merchant_webhook_endpoints", ["tenant_id", "enabled"],
    )
    op.create_table(
        "merchant_webhook_deliveries",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "endpoint_id", sa.String(length=36),
            sa.ForeignKey("merchant_webhook_endpoints.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "tenant_id", sa.String(length=36),
            sa.ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column(
            "payment_id", sa.String(length=36),
            sa.ForeignKey("payments.id", ondelete="RESTRICT"), nullable=False,
        ),
        sa.Column("event_id", sa.String(length=36), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "endpoint_id"],
            ["merchant_webhook_endpoints.tenant_id", "merchant_webhook_endpoints.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "payment_id"],
            ["payments.tenant_id", "payments.id"],
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "endpoint_id", "event_id", name="uq_merchant_webhook_endpoint_event"
        ),
        sa.UniqueConstraint(
            "tenant_id", "id", name="uq_webhook_deliveries_tenant_id"
        ),
    )
    op.create_index(
        "ix_merchant_webhook_deliveries_due",
        "merchant_webhook_deliveries", ["status", "available_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_merchant_webhook_deliveries_due", table_name="merchant_webhook_deliveries"
    )
    op.drop_table("merchant_webhook_deliveries")
    op.drop_index(
        "ix_merchant_webhook_endpoints_tenant_enabled",
        table_name="merchant_webhook_endpoints",
    )
    op.drop_table("merchant_webhook_endpoints")
