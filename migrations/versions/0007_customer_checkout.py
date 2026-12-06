"""Verified Telegram identity and durable customer checkout."""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("customers", sa.Column("telegram_verified_at", sa.DateTime(timezone=True)))
    op.add_column("customers", sa.Column("checkout_language", sa.String(2)))
    op.add_column("customers", sa.Column("checkout_message_id", sa.BigInteger()))
    op.create_table(
        "checkout_invites",
        sa.Column("customer_id", sa.String(36), sa.ForeignKey("customers.id"), primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "checkout_orders",
        sa.Column("payment_id", sa.String(36), sa.ForeignKey("payments.id"), primary_key=True),
        sa.Column("quota_bytes", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("quoted_toman", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("renewal", sa.JSON()),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "status IN ('awaiting','review','applying','applied','cancelled')",
            name="ck_checkout_status",
        ),
        sa.CheckConstraint("quota_bytes > 0", name="ck_checkout_quota"),
    )
    op.create_index("ix_checkout_orders_status", "checkout_orders", ["status"])
    op.create_index("ix_checkout_orders_expires_at", "checkout_orders", ["expires_at"])
    op.create_table(
        "checkout_notices",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "order_id", sa.String(36), sa.ForeignKey("checkout_orders.payment_id"), nullable=False
        ),
        sa.Column("audience", sa.String(8), nullable=False),
        sa.Column("event", sa.String(12), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_checkout_notices_order_id", "checkout_notices", ["order_id"])
    op.create_index("ix_checkout_notices_audience", "checkout_notices", ["audience"])


def downgrade() -> None:
    db = op.get_bind()
    if db.execute(sa.text("SELECT 1 FROM checkout_orders LIMIT 1")).first() is not None:
        raise RuntimeError("Checkout history exists; restore a verified backup before downgrading")
    op.drop_table("checkout_notices")
    op.drop_table("checkout_orders")
    op.drop_table("checkout_invites")
    op.drop_column("customers", "checkout_message_id")
    op.drop_column("customers", "checkout_language")
    op.drop_column("customers", "telegram_verified_at")
