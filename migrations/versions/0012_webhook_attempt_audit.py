"""Record immutable merchant webhook delivery attempt history."""

import sqlalchemy as sa
from alembic import op

revision = "0012_webhook_attempt_audit"
down_revision = "0011_webhook_delivery_management"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Batch mode supports SQLite's table-rebuild strategy while remaining
    # compatible with PostgreSQL. The composite FK below requires this key.
    with op.batch_alter_table("merchant_webhook_deliveries") as batch_op:
        batch_op.create_unique_constraint(
            "uq_webhook_deliveries_tenant_id",
            ["tenant_id", "id"],
        )
    op.create_table(
        "merchant_webhook_attempts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), nullable=False),
        sa.Column("delivery_id", sa.String(length=36), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(length=24), nullable=False, server_default="processing"),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id", "delivery_id"],
            ["merchant_webhook_deliveries.tenant_id", "merchant_webhook_deliveries.id"],
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "delivery_id", "attempt_number", name="uq_webhook_attempt_sequence"
        ),
    )
    op.create_index(
        "ix_webhook_attempts_delivery",
        "merchant_webhook_attempts",
        ["delivery_id", "attempt_number"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_webhook_attempts_delivery", table_name="merchant_webhook_attempts"
    )
    op.drop_table("merchant_webhook_attempts")
    with op.batch_alter_table("merchant_webhook_deliveries") as batch_op:
        batch_op.drop_constraint(
            "uq_webhook_deliveries_tenant_id",
            type_="unique",
        )
