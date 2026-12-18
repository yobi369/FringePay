"""Audit merchant webhook signing-secret rotations."""

import sqlalchemy as sa
from alembic import op

revision = "0013_webhook_secret_rotation"
down_revision = "0012_webhook_attempt_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "merchant_webhook_secret_rotations",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), nullable=False),
        sa.Column("endpoint_id", sa.String(length=36), nullable=False),
        sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("previous_secret_valid_until", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "endpoint_id"],
            ["merchant_webhook_endpoints.tenant_id", "merchant_webhook_endpoints.id"],
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_webhook_secret_rotations_endpoint_time",
        "merchant_webhook_secret_rotations",
        ["tenant_id", "endpoint_id", "rotated_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_webhook_secret_rotations_endpoint_time",
        table_name="merchant_webhook_secret_rotations",
    )
    op.drop_table("merchant_webhook_secret_rotations")
