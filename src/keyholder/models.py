from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Backend(Base):
    __tablename__ = "backends"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), default="marzban")
    # Nonsecret configuration identities, never credentials or caller-controlled URLs.
    config_ref: Mapped[str] = mapped_column(String(64), default="default")


class Customer(Base):
    __tablename__ = "customers"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'disabled', 'revoked')", name="ck_customer_status"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    name: Mapped[str] = mapped_column(String(200))
    telegram: Mapped[str | None] = mapped_column(String(64), nullable=True)
    telegram_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checkout_language: Mapped[str | None] = mapped_column(String(2))
    checkout_message_id: Mapped[int | None] = mapped_column(BigInteger)
    phone: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    token_encrypted: Mapped[str | None] = mapped_column(String(512), nullable=True)
    policy: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    mapping: Mapped["CustomerMapping"] = relationship(cascade="all, delete-orphan", uselist=False)


Index(
    "uq_customers_telegram",
    func.lower(Customer.telegram),
    unique=True,
    sqlite_where=text("telegram IS NOT NULL"),
    postgresql_where=text("telegram IS NOT NULL"),
)
Index(
    "uq_customers_phone",
    Customer.phone,
    unique=True,
    sqlite_where=text("phone IS NOT NULL"),
    postgresql_where=text("phone IS NOT NULL"),
)


class CustomerMapping(Base):
    __tablename__ = "customer_mappings"
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), primary_key=True)
    backend_id: Mapped[str] = mapped_column(ForeignKey("backends.id"))
    upstream_username: Mapped[str] = mapped_column(String(32))


class ApplicationData(Base):
    """Small backend defaults and legacy policy rollback archives."""

    __tablename__ = "application_data"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Registration(Base):
    """One canonical identity per upstream account, enforced by the database."""

    __tablename__ = "registrations"
    backend_id: Mapped[str] = mapped_column(ForeignKey("backends.id"), primary_key=True)
    upstream_username: Mapped[str] = mapped_column(String(32), primary_key=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), unique=True)


# Register the private ledger on the same metadata for migrations and recovery.
from keyholder import billing_models as billing_models  # noqa: E402
from keyholder import checkout_models as checkout_models  # noqa: E402
