"""Add Telegram shop accounts, offers, and pre-payment orders."""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "shop_accounts",
        sa.Column("telegram_id", sa.String(16), primary_key=True),
        sa.Column("language", sa.String(2), nullable=False),
        sa.Column("message_id", sa.BigInteger()),
        sa.Column("referral_code", sa.String(32), nullable=False, unique=True),
        sa.Column(
            "referrer_id",
            sa.String(16),
            sa.ForeignKey("shop_accounts.telegram_id", deferrable=True, initially="DEFERRED"),
        ),
    )
    op.create_index("ix_shop_accounts_referrer_id", "shop_accounts", ["referrer_id"])
    op.create_table(
        "shop_services",
        sa.Column("customer_id", sa.String(36), sa.ForeignKey("customers.id"), primary_key=True),
        sa.Column(
            "telegram_id", sa.String(16), sa.ForeignKey("shop_accounts.telegram_id"), nullable=False
        ),
    )
    op.create_index("ix_shop_services_telegram_id", "shop_services", ["telegram_id"])
    op.create_table(
        "shop_promos",
        sa.Column("code", sa.String(32), primary_key=True),
        sa.Column("percent", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.CheckConstraint("percent BETWEEN 1 AND 99", name="ck_shop_promo_percent"),
    )
    op.create_table(
        "shop_orders",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "telegram_id", sa.String(16), sa.ForeignKey("shop_accounts.telegram_id"), nullable=False
        ),
        sa.Column("customer_id", sa.String(36), sa.ForeignKey("customers.id")),
        sa.Column("backend_id", sa.String(64), sa.ForeignKey("backends.id"), nullable=False),
        sa.Column("reserved_username", sa.String(32)),
        sa.Column("kind", sa.String(5), nullable=False),
        sa.Column("quota_gib", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("list_toman", sa.BigInteger(), nullable=False),
        sa.Column("intro_toman", sa.BigInteger(), nullable=False),
        sa.Column("promo_code", sa.String(32), sa.ForeignKey("shop_promos.code")),
        sa.Column("promo_toman", sa.BigInteger(), nullable=False),
        sa.Column("receiving_account", sa.String(64), nullable=False),
        sa.Column("payment_id", sa.String(36), sa.ForeignKey("payments.id"), unique=True),
        sa.Column("receipt", sa.JSON()),
        sa.Column("proof_digest", sa.String(64), unique=True),
        sa.Column("plan", sa.JSON()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True)),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
        sa.Column("owner_notified_at", sa.DateTime(timezone=True)),
        sa.Column("customer_notified_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("backend_id", "reserved_username", name="uq_shop_reserved_username"),
        sa.CheckConstraint(
            "status IN ('draft','awaiting','review','applying','applied','cancelled')",
            name="ck_shop_order_status",
        ),
        sa.CheckConstraint("kind IN ('new','renew','trial')", name="ck_shop_order_kind"),
    )
    for name in ("telegram_id", "customer_id", "status"):
        op.create_index(f"ix_shop_orders_{name}", "shop_orders", [name])


def downgrade() -> None:
    db = op.get_bind()
    if any(
        db.execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first() is not None
        for table in ("shop_orders", "shop_promos", "shop_accounts")
    ):
        raise RuntimeError("Cannot downgrade a populated shop")
    op.drop_table("shop_orders")
    op.drop_table("shop_services")
    op.drop_table("shop_promos")
    op.drop_table("shop_accounts")
