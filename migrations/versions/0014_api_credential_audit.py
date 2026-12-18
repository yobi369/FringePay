"""Add tenant-scoped API credential lifecycle audit history."""

import sqlalchemy as sa
from alembic import op

revision = "0014_api_credential_audit"
down_revision = "0013_webhook_secret_rotation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("api_credentials") as batch_op:
        batch_op.create_unique_constraint(
            "uq_api_credentials_tenant_id",
            ["tenant_id", "id"],
        )
    op.create_table(
        "api_credential_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=36), nullable=False),
        sa.Column("credential_id", sa.String(length=36), nullable=False),
        sa.Column("action", sa.String(length=24), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.String(length=256), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "credential_id"],
            ["api_credentials.tenant_id", "api_credentials.id"],
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_api_credential_events_tenant_time",
        "api_credential_events",
        ["tenant_id", "occurred_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_api_credential_events_tenant_time",
        table_name="api_credential_events",
    )
    op.drop_table("api_credential_events")
    with op.batch_alter_table("api_credentials") as batch_op:
        batch_op.drop_constraint(
            "uq_api_credentials_tenant_id",
            type_="unique",
        )
