"""Track merchant webhook manual replay counts."""

import sqlalchemy as sa
from alembic import op

revision = "0011_webhook_delivery_management"
down_revision = "0010_merchant_webhook_delivery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "merchant_webhook_deliveries",
        sa.Column("replay_count", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("merchant_webhook_deliveries", "replay_count")
