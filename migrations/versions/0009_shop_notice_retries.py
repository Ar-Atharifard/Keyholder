"""Defer failed checkout notice deliveries so later orders can proceed."""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("owner_notice_retry_at", "customer_notice_retry_at"):
        op.add_column("shop_orders", sa.Column(name, sa.DateTime(timezone=True)))


def downgrade() -> None:
    for name in ("owner_notice_retry_at", "customer_notice_retry_at"):
        op.drop_column("shop_orders", name)
