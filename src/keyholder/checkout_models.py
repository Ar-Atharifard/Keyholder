"""Customer checkout state linked to the existing payment ledger."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from keyholder.models import Base, now


class CheckoutInvite(Base):
    __tablename__ = "checkout_invites"
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CheckoutOrder(Base):
    __tablename__ = "checkout_orders"
    __table_args__ = (
        CheckConstraint(
            "status IN ('awaiting','review','applying','applied','cancelled')",
            name="ck_checkout_status",
        ),
        CheckConstraint("quota_bytes > 0", name="ck_checkout_quota"),
    )
    payment_id: Mapped[str] = mapped_column(ForeignKey("payments.id"), primary_key=True)
    quota_bytes: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16), index=True)
    quoted_toman: Mapped[int] = mapped_column(BigInteger)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    renewal: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CheckoutNotice(Base):
    __tablename__ = "checkout_notices"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("checkout_orders.payment_id"), index=True)
    audience: Mapped[str] = mapped_column(String(8), index=True)
    event: Mapped[str] = mapped_column(String(12))
    attempts: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ShopAccount(Base):
    __tablename__ = "shop_accounts"

    telegram_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    language: Mapped[str] = mapped_column(String(2))
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    referral_code: Mapped[str] = mapped_column(String(32), unique=True)
    referrer_id: Mapped[str | None] = mapped_column(
        ForeignKey("shop_accounts.telegram_id", deferrable=True, initially="DEFERRED"), index=True
    )


class ShopService(Base):
    __tablename__ = "shop_services"

    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), primary_key=True)
    telegram_id: Mapped[str] = mapped_column(ForeignKey("shop_accounts.telegram_id"), index=True)


class ShopPromo(Base):
    __tablename__ = "shop_promos"
    __table_args__ = (CheckConstraint("percent BETWEEN 1 AND 99", name="ck_shop_promo_percent"),)

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    percent: Mapped[int]
    enabled: Mapped[bool]


class ShopOrder(Base):
    __tablename__ = "shop_orders"
    __table_args__ = (
        UniqueConstraint("backend_id", "reserved_username", name="uq_shop_reserved_username"),
        CheckConstraint(
            "status IN ('draft','awaiting','review','applying','applied','cancelled')",
            name="ck_shop_order_status",
        ),
        CheckConstraint("kind IN ('new','renew','trial')", name="ck_shop_order_kind"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    telegram_id: Mapped[str] = mapped_column(ForeignKey("shop_accounts.telegram_id"), index=True)
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"), index=True)
    backend_id: Mapped[str] = mapped_column(ForeignKey("backends.id"))
    reserved_username: Mapped[str | None] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(5))
    quota_gib: Mapped[int]
    status: Mapped[str] = mapped_column(String(10), index=True)
    list_toman: Mapped[int] = mapped_column(BigInteger)
    intro_toman: Mapped[int] = mapped_column(BigInteger, default=0)
    promo_code: Mapped[str | None] = mapped_column(ForeignKey("shop_promos.code"))
    promo_toman: Mapped[int] = mapped_column(BigInteger, default=0)
    receiving_account: Mapped[str] = mapped_column(String(64))
    payment_id: Mapped[str | None] = mapped_column(ForeignKey("payments.id"), unique=True)
    receipt: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    proof_digest: Mapped[str | None] = mapped_column(String(64), unique=True)
    plan: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    owner_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    customer_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    owner_notice_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    customer_notice_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
