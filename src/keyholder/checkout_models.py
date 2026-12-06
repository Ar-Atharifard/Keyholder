"""Customer checkout state linked to the existing payment ledger."""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, CheckConstraint, DateTime, ForeignKey, String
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
