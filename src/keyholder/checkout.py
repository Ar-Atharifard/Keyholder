"""Persist checkout state and reconcile absolute Marzban renewal targets."""

import asyncio
import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from keyholder import admin_operations as operator
from keyholder import billing
from keyholder.backends.base import UpstreamError
from keyholder.billing_models import Payment
from keyholder.checkout_models import (
    CheckoutInvite,
    CheckoutNotice,
    CheckoutOrder,
    ShopOrder,
    ShopService,
)
from keyholder.config import Settings
from keyholder.db import begin_business_write
from keyholder.models import Customer, now

GIB = 1024**3
DAYS = 30
INVOICE_WINDOW = timedelta(hours=1)
REUSE_DELAY = timedelta(days=1)
PENDING = ("awaiting", "review")
PANEL_STATES = {"active", "limited", "expired"}
APPLY_LOCK = Lock()


class Actor(BaseModel):
    telegram_id: str = Field(pattern=r"^[1-9][0-9]{0,15}$", max_length=16)


class LinkInput(Actor):
    code: str = Field(pattern=r"^[A-Za-z0-9_-]{24,64}$")
    language: Literal["en", "fa"]


class LanguageInput(Actor):
    language: Literal["en", "fa"]


class OrderInput(Actor):
    quota_gib: int = Field(ge=1, le=10_000)
    price_toman: int = Field(ge=1, le=10**13)


class OrderIdentity(BaseModel):
    order_id: UUID


class ApproveInput(OrderIdentity):
    reference: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
    received_at: AwareDatetime
    amount_toman: int = Field(gt=0, le=10**13)


def settings(app: FastAPI) -> Settings:
    conf = cast(Settings, app.state.settings)
    if not conf.checkout_key.get_secret_value():
        raise HTTPException(503, "Checkout is unavailable")
    return conf


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def linked(db: Session, telegram_id: str) -> Customer:
    row = db.scalar(
        select(Customer).where(
            Customer.telegram == telegram_id,
            Customer.telegram_verified_at.is_not(None),
            Customer.status == "active",
        )
    )
    if row is None:
        raise HTTPException(404, "Ask the owner for a Telegram linking invitation")
    return row


def redeem(db: Session, body: LinkInput) -> Customer:
    begin_business_write(db)
    invite = db.scalar(select(CheckoutInvite).where(CheckoutInvite.digest == digest(body.code)))
    if invite is None or invite.expires_at.replace(tzinfo=UTC) <= now():
        raise HTTPException(404, "Invitation is invalid or expired")
    row = billing.require(db, Customer, invite.customer_id)
    require_legacy_link(db, row.id)
    assigned = db.scalar(select(Customer.id).where(Customer.telegram == body.telegram_id))
    if (
        row.status != "active"
        or assigned not in (None, row.id)
        or (row.telegram_verified_at is not None and row.telegram != body.telegram_id)
    ):
        raise HTTPException(409, "Account linking requires owner review")
    row.telegram, row.telegram_verified_at = body.telegram_id, now()
    row.checkout_language = body.language
    row.checkout_message_id = None
    db.delete(invite)
    try:
        db.commit()
    except IntegrityError:
        raise HTTPException(409, "Account linking requires owner review") from None
    return row


def open_order(db: Session, customer_id: str) -> CheckoutOrder | None:
    return db.scalar(
        select(CheckoutOrder)
        .join(Payment)
        .where(
            Payment.customer_id == customer_id,
            or_(
                CheckoutOrder.status.in_(("review", "applying")),
                (CheckoutOrder.status == "awaiting") & (CheckoutOrder.expires_at > now()),
            ),
        )
        .order_by(Payment.created_at.desc())
        .limit(1)
    )


def shop_order_pending(db: Session, customer_id: str) -> bool:
    return (
        db.scalar(
            select(ShopOrder.id)
            .where(
                ShopOrder.customer_id == customer_id,
                or_(
                    ShopOrder.status.in_(("review", "applying")),
                    (ShopOrder.status == "awaiting") & (ShopOrder.expires_at > now()),
                ),
            )
            .limit(1)
        )
        is not None
    )


def require_legacy_link(db: Session, customer_id: str) -> None:
    if db.get(ShopService, customer_id) is not None:
        raise HTTPException(409, "This service is already assigned through the customer shop")


def issue_invite(db: Session, customer_id: str, conf: Settings) -> dict[str, str]:
    begin_business_write(db)
    customer = billing.require(db, Customer, customer_id)
    require_legacy_link(db, customer_id)
    if customer.status != "active":
        raise HTTPException(409, "Customer must be active in Keyholder")
    raw = secrets.token_urlsafe(24)
    expiry = now() + timedelta(minutes=30)
    row = db.get(CheckoutInvite, customer_id)
    if row is None:
        db.add(CheckoutInvite(customer_id=customer_id, digest=digest(raw), expires_at=expiry))
    else:
        row.digest, row.expires_at = digest(raw), expiry
    db.commit()
    return {"invite": f"https://t.me/{conf.checkout_bot_username}?start={raw}"}


def unlink(db: Session, customer_id: str) -> dict[str, bool]:
    begin_business_write(db)
    row = billing.require(db, Customer, customer_id)
    require_legacy_link(db, customer_id)
    if open_order(db, customer_id) or shop_order_pending(db, customer_id):
        raise HTTPException(409, "Resolve the open checkout before unlinking")
    row.telegram = None if row.telegram_verified_at is not None else row.telegram
    row.telegram_verified_at = None
    row.checkout_language = None
    row.checkout_message_id = None
    if invite := db.get(CheckoutInvite, customer_id):
        db.delete(invite)
    db.commit()
    return {"unlinked": True}


def view(db: Session, order: CheckoutOrder, *, detail: bool = False) -> dict[str, Any]:
    payment = billing.require(db, Payment, order.payment_id)
    customer = billing.require(db, Customer, payment.customer_id) if detail else None
    return invoice_view(order, payment, customer)


def invoice_view(
    order: CheckoutOrder, payment: Payment, customer: Customer | None = None
) -> dict[str, Any]:
    value = {
        "id": order.payment_id,
        "status": effective_status(order),
        "issued_at": billing.timestamp(payment.created_at),
        "expires_at": billing.timestamp(order.expires_at),
        "quoted_toman": order.quoted_toman,
        "quota_gib": order.quota_bytes // GIB,
        "total_toman": payment.amount_minor // 10,
    }
    if customer is not None:
        value.update(
            customer=customer.name,
            bank_reference=payment.reference,
            receiving_account=payment.receiving_account,
            can_approve=order.status == "applying" or tap_open(order),
        )
    return value


def order_for(db: Session, telegram_id: str, identifier: UUID) -> CheckoutOrder:
    customer = linked(db, telegram_id)
    order = db.get(CheckoutOrder, str(identifier))
    if order is None or billing.require(db, Payment, order.payment_id).customer_id != customer.id:
        raise HTTPException(404, "Checkout order not found")
    return order


def check_offer(app: FastAPI, db: Session, body: OrderInput) -> tuple[str, str]:
    customer = linked(db, body.telegram_id)
    backend, username = customer_panel(customer)
    has_order = open_order(db, customer.id) is not None
    db.rollback()
    if not has_order:
        token = operator.APPLICATION.set(app)
        try:
            old = asyncio.run(panel("checkout-read", backend, username))
            renewal_target(old, body.quota_gib * GIB, int(now().timestamp()))
        except (operator.OperatorError, UpstreamError, TimeoutError, PermissionError):
            raise HTTPException(503, "Could not verify the current plan; try later") from None
        finally:
            operator.APPLICATION.reset(token)
    return backend, username


def effective_status(order: CheckoutOrder) -> str:
    if order.status == "awaiting" and order.expires_at.replace(tzinfo=UTC) <= now():
        return "expired"
    return order.status


def transfer_amount(db: Session, account: str, quoted: int, at: datetime) -> int:
    # The same write transaction covers all price bands and concurrent bot requests.
    # Keep recently cancelled, approved and expired amounts out of circulation too.
    low = quoted - min(999, max(1, quoted // 100))
    upper, lower = (quoted - 1) * 10, low * 10
    cutoff = at - REUSE_DELAY
    busy = set(
        db.scalars(
            select(Payment.amount_minor)
            .outerjoin(CheckoutOrder, CheckoutOrder.payment_id == Payment.id)
            .where(
                Payment.receiving_account == account,
                Payment.amount_minor.between(lower, upper),
                or_(
                    CheckoutOrder.expires_at > cutoff,
                    and_(CheckoutOrder.payment_id.is_(None), Payment.received_at > cutoff),
                ),
            )
        )
    )
    free = [value for value in range(low, quoted) if value * 10 not in busy]
    if not free:
        raise HTTPException(503, "Invoice amounts are temporarily exhausted")
    return secrets.choice(free)


def create(
    db: Session, body: OrderInput, conf: Settings, expected: tuple[str, str]
) -> dict[str, Any]:
    begin_business_write(db)
    customer = linked(db, body.telegram_id)
    if customer_panel(customer) != expected:
        raise HTTPException(409, "Customer mapping changed. Request a fresh quote.")
    existing = open_order(db, customer.id)
    if existing is None:
        if (
            body.quota_gib not in conf.checkout_quota_gib
            or body.price_toman != body.quota_gib * conf.checkout_price_toman_per_gib
        ):
            raise HTTPException(409, "Price or available quota changed. Request a fresh quote.")
        issued = now().replace(microsecond=0)
        recent = db.scalar(
            select(func.count())
            .select_from(CheckoutOrder)
            .join(Payment)
            .where(
                Payment.customer_id == customer.id,
                Payment.created_at > issued - INVOICE_WINDOW,
            )
        )
        if recent is not None and recent >= 3:
            raise HTTPException(429, "Too many new invoices; resume an existing one or try later")
        exact = transfer_amount(db, conf.checkout_receiving_account, body.price_toman, issued)
        row = billing.create_payment(
            db,
            {
                "customer_id": customer.id,
                "amount": str(exact),
                "unit": "toman",
                "currency": "IRR",
                "receiving_account": conf.checkout_receiving_account,
                "received_at": issued,
                "created_at": issued,
            },
        )
        existing = CheckoutOrder(
            payment_id=row["id"],
            quota_bytes=body.quota_gib * GIB,
            quoted_toman=body.price_toman,
            status="awaiting",
            expires_at=issued + INVOICE_WINDOW,
        )
        db.add(existing)
        db.flush()
        queue(db, existing, "admin", "awaiting")
    payment = billing.require(db, Payment, existing.payment_id)
    if existing.quota_bytes != body.quota_gib * GIB or existing.quoted_toman != body.price_toman:
        raise HTTPException(409, "Resume your open checkout or cancel it before changing quota")
    if payment.receiving_account != conf.checkout_receiving_account:
        raise HTTPException(409, "Receiving account changed. Ask the owner for instructions.")
    db.commit()
    return view(db, existing)


def queue(db: Session, order: CheckoutOrder, audience: str, event: str) -> None:
    db.execute(
        update(CheckoutNotice)
        .where(
            CheckoutNotice.order_id == order.payment_id,
            CheckoutNotice.audience == audience,
            CheckoutNotice.sent_at.is_(None),
        )
        .values(sent_at=now())
    )
    db.add(
        CheckoutNotice(
            id=str(uuid4()),
            order_id=order.payment_id,
            audience=audience,
            event=event,
            next_attempt_at=now(),
        )
    )


def notify_pending(db: Session, audience: str) -> list[dict[str, Any]]:
    query = (
        select(CheckoutNotice, CheckoutOrder, Payment, Customer)
        .join(CheckoutOrder, CheckoutNotice.order_id == CheckoutOrder.payment_id)
        .join(Payment, Payment.id == CheckoutOrder.payment_id)
        .join(Customer, Customer.id == Payment.customer_id)
        .where(
            CheckoutNotice.audience == audience,
            CheckoutNotice.sent_at.is_(None),
            CheckoutNotice.next_attempt_at <= now(),
            CheckoutNotice.event == CheckoutOrder.status,
        )
        .order_by(CheckoutNotice.next_attempt_at, CheckoutNotice.id)
        .limit(20)
    )
    if audience == "admin":
        query = query.where(
            or_(CheckoutOrder.status != "awaiting", CheckoutOrder.expires_at > now())
        )
    if audience == "customer":
        query = query.where(Customer.telegram_verified_at.is_not(None), Customer.status == "active")
    result = []
    for notice, order, payment, customer in db.execute(query):
        data = {
            "notice_id": notice.id,
            **invoice_view(order, payment, customer if audience == "admin" else None),
        }
        if audience == "customer":
            data["telegram_id"] = customer.telegram
        result.append(data)
    return result


def notice_result(db: Session, identifier: UUID, audience: str, sent: bool) -> dict[str, bool]:
    begin_business_write(db)
    row = billing.require(db, CheckoutNotice, str(identifier))
    if row.audience != audience:
        raise HTTPException(404, "Notice not found")
    if row.sent_at is None:
        if sent:
            row.sent_at = now()
        else:
            row.attempts += 1
            row.next_attempt_at = now() + timedelta(
                seconds=min(3600, 30 * 2 ** min(7, row.attempts))
            )
        db.commit()
    return {"acknowledged": True}


def cancel(db: Session, order: CheckoutOrder, *, owner: bool = False) -> dict[str, Any]:
    if order.status not in PENDING:
        raise HTTPException(409, "This order can no longer be cancelled")
    billing.payment_action(db, order.payment_id, "void", {}, checkout=True)
    order.finished_at, order.status = now(), "cancelled"
    if owner:
        queue(db, order, "customer", "cancelled")
    db.commit()
    return view(db, order, detail=owner)


def panel_snapshot(db: Session, order: CheckoutOrder) -> tuple[str, str]:
    customer = billing.require(
        db, Customer, billing.require(db, Payment, order.payment_id).customer_id
    )
    return customer_panel(customer)


def customer_panel(customer: Customer) -> tuple[str, str]:
    if customer.status != "active" or customer.mapping is None:
        raise HTTPException(409, "Review the customer's account before checkout")
    return customer.mapping.backend_id, customer.mapping.upstream_username


async def panel(operation: str, backend: str, username: str, **kwargs: Any) -> dict[str, Any]:
    token = operator.SELECTED.set(backend)
    try:
        async with asyncio.timeout(5 if operation == "checkout-read" else 7):
            return cast(
                dict[str, Any],
                await operator.panel_operation(operation, {"username": username, **kwargs}),
            )
    finally:
        operator.SELECTED.reset(token)


def renewal_target(old: dict[str, Any], quota: int, at: int) -> dict[str, int]:
    limit, expiry, used = (old[k] for k in ("data_limit", "expire", "used_traffic"))
    if (
        old["status"] not in PANEL_STATES
        or old.get("reset_strategy", "no_reset") != "no_reset"
        or not all(type(v) is int for v in (limit, expiry, used))
        or limit <= 0
        or used < 0
        or expiry < 0
    ):
        raise HTTPException(409, "This panel plan requires manual review")
    active = (expiry == 0 or expiry > at) and old["status"] != "expired"
    target_limit = (max(limit, used) if active else used) + quota
    if target_limit > 2**63 - 1:
        raise HTTPException(409, "Renewed allowance exceeds the supported limit")
    return {"data_limit": target_limit, "expire": max(expiry, at + DAYS * 86400)}


def verify_transfer(order: CheckoutOrder, payment: Payment, body: ApproveInput) -> None:
    received = body.received_at.astimezone(UTC)
    if body.amount_toman * 10 != payment.amount_minor:
        raise HTTPException(409, "Bank amount does not match the exact invoice")
    if (
        not payment.created_at.replace(tzinfo=UTC)
        <= received
        < order.expires_at.replace(tzinfo=UTC)
    ):
        raise HTTPException(409, "Bank transfer is outside this invoice window")
    if received > now():
        raise HTTPException(422, "Bank transaction time cannot be in the future")
    if payment.status == "confirmed" and received != payment.received_at.replace(tzinfo=UTC):
        raise HTTPException(409, "Retry with the recorded bank transaction time")


def tap_open(order: CheckoutOrder) -> bool:
    return order.status in PENDING and now() < order.expires_at.replace(tzinfo=UTC) + REUSE_DELAY


def validate_approval(order: CheckoutOrder, payment: Payment, body: OrderIdentity) -> None:
    if isinstance(body, ApproveInput):
        verify_transfer(order, payment, body)
        if payment.status == "confirmed" and payment.reference != body.reference.upper():
            raise HTTPException(409, "Retry with the verified bank reference")
    elif order.status in PENDING and not tap_open(order):
        raise HTTPException(409, "Approval button expired. Reconcile this transfer manually.")


def record_approval(
    db: Session, body: OrderIdentity, identity: tuple[str, str], old: dict[str, Any]
) -> None:
    """Commit the ledger and renewal target before attempting any panel write."""
    identifier = str(body.order_id)
    reference = body.reference.upper() if isinstance(body, ApproveInput) else None
    backend, username = identity
    begin_business_write(db)
    order = billing.require(db, CheckoutOrder, identifier)
    payment = billing.require(db, Payment, identifier)
    if (
        order.status not in PENDING
        or payment.status != "pending"
        or panel_snapshot(db, order) != (backend, username)
    ):
        raise HTTPException(409, "Order changed; review it again")
    validate_approval(order, payment, body)
    target = renewal_target(old, order.quota_bytes, int(now().timestamp()))
    if reference and db.scalar(
        select(Payment.id).where(
            Payment.receiving_account == payment.receiving_account,
            func.upper(Payment.reference) == reference,
            or_(Payment.status != "void", Payment.confirmed_at.is_not(None)),
        )
    ):
        raise HTTPException(409, "Bank reference already recorded")
    purchase = billing.create_purchase(
        db,
        {
            "customer_id": payment.customer_id,
            "amount": str(payment.amount_minor),
            "currency": "IRR",
            "unit": "currency",
            "description": "30-day Telegram renewal",
            "quota_bytes": order.quota_bytes,
            "duration_days": DAYS,
            "purchased_at": now(),
        },
    )
    payment.reference = reference
    if isinstance(body, ApproveInput):
        payment.received_at = body.received_at.astimezone(UTC)
    else:
        payment.received_at = now()
        payment.notes = (
            "Owner verified in Telegram. Recorded time is approval time; "
            "bank timestamp and reference were not supplied."
        )
    billing.payment_action(db, identifier, "confirm", {}, checkout=True)
    billing.payment_action(
        db,
        identifier,
        "allocate",
        {"purchase_id": purchase["id"], "amount": str(payment.amount_minor)},
        checkout=True,
    )
    order.renewal = {
        "backend": backend,
        "username": username,
        "previous": {key: old[key] for key in target},
        "target": target,
    }
    order.status = "applying"
    db.commit()


def approve(app: FastAPI, body: OrderIdentity) -> dict[str, Any]:
    identifier = str(body.order_id)
    sessions = app.state.sessions
    with APPLY_LOCK:
        with sessions() as db:
            order = billing.require(db, CheckoutOrder, identifier)
            payment = billing.require(db, Payment, identifier)
            if order.status not in {"awaiting", "review", "applying", "applied"}:
                raise HTTPException(409, "This invoice is closed; reconcile the transfer manually")
            initial = order.status in PENDING
            validate_approval(order, payment, body)
            if order.status == "applied":
                return view(db, order, detail=True)
            backend, username = panel_snapshot(db, order)
        if initial:
            try:
                old = asyncio.run(panel("checkout-read", backend, username))
            except (operator.OperatorError, UpstreamError, TimeoutError, PermissionError):
                raise HTTPException(
                    503, "Panel unavailable; approval has not been recorded"
                ) from None
            with sessions() as db:
                try:
                    record_approval(db, body, (backend, username), old)
                except IntegrityError:
                    raise HTTPException(409, "Conflicting bank reference or approval") from None
        with sessions() as db:
            order = billing.require(db, CheckoutOrder, identifier)
            plan = order.renewal
            result = view(db, order, detail=True)
        assert plan is not None
        if (plan["backend"], plan["username"]) != (backend, username):
            return {**result, "manual_review": True}
        try:
            outcome = asyncio.run(panel("checkout-write", backend, username, plan=plan))
        except (operator.OperatorError, UpstreamError, TimeoutError, PermissionError):
            return {**result, "retry": True}
        if not outcome["applied"]:
            return {**result, "manual_review": True}
        with sessions() as db:
            begin_business_write(db)
            order = billing.require(db, CheckoutOrder, identifier)
            if order.status == "applying":
                order.status, order.finished_at = "applied", now()
                queue(db, order, "customer", "applied")
                db.commit()
            return view(db, order, detail=True)
