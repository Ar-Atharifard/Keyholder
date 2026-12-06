"""Transactional Telegram orders and resumable panel fulfillment."""

import asyncio
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from pydantic import Field
from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from keyholder import admin_operations as operator
from keyholder import billing, checkout
from keyholder.api.admin import register_customer
from keyholder.backends.base import UpstreamError
from keyholder.billing_models import Payment, Refund
from keyholder.checkout_models import ShopAccount, ShopOrder, ShopPromo, ShopService
from keyholder.config import Settings
from keyholder.db import begin_business_write
from keyholder.models import Backend, Customer, Registration, now
from keyholder.schemas import CustomerCreate
from keyholder.vault import decrypt

PAYABLE = ("draft", "awaiting")
PANEL_ERRORS = (operator.OperatorError, UpstreamError, TimeoutError, PermissionError)
WINDOW = timedelta(hours=24)


class Start(checkout.LanguageInput):
    referral_code: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,32}$")


class Offer(checkout.Actor):
    kind: Literal["new", "renew", "trial"]
    quota_gib: int = Field(default=1, ge=1, le=100)
    username: str | None = Field(default=None, pattern=r"^[a-zA-Z][a-zA-Z0-9]{2,26}$")
    service: str | None = Field(default=None, max_length=36)


class Proof(checkout.Actor):
    text: str | None = Field(default=None, min_length=4, max_length=1000)
    file_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,256}$")
    file_unique_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,128}$")
    file_size: int | None = Field(default=None, gt=0, lt=3_000_000)


def settings(app: FastAPI) -> Settings:
    conf = checkout.settings(app)
    if not conf.checkout_shop_plans:
        raise HTTPException(404, "Self-service shop is unavailable")
    return conf


def start(db: Session, body: Start) -> None:
    begin_business_write(db)
    account = db.get(ShopAccount, body.telegram_id)
    if not account:
        referral = (
            db.scalar(select(ShopAccount).where(ShopAccount.referral_code == body.referral_code))
            if body.referral_code
            else None
        )
        existing = verified(db, body.telegram_id)
        account = ShopAccount(
            telegram_id=body.telegram_id,
            language=body.language,
            referral_code=secrets.token_urlsafe(15),
            referrer_id=referral.telegram_id if referral and not existing else None,
        )
        db.add(account)
    else:
        account.language = body.language
    db.commit()


def verified(db: Session, actor: str) -> Customer | None:
    return db.scalar(
        select(Customer).where(
            Customer.telegram == actor, Customer.telegram_verified_at.is_not(None)
        )
    )


def services(db: Session, actor: str) -> list[Customer]:
    return list(
        db.scalars(
            select(Customer)
            .outerjoin(ShopService, ShopService.customer_id == Customer.id)
            .where(
                Customer.status == "active",
                or_(
                    ShopService.telegram_id == actor,
                    ShopService.customer_id.is_(None)
                    & (Customer.telegram == actor)
                    & Customer.telegram_verified_at.is_not(None),
                ),
            )
            .order_by(Customer.created_at, Customer.id)
        )
    )


def belongs_to(db: Session, customer: Customer, actor: str) -> bool:
    relation = db.get(ShopService, customer.id)
    if relation is not None:
        return relation.telegram_id == actor
    return customer.telegram == actor and customer.telegram_verified_at is not None


def owned(db: Session, actor: str, identifier: str) -> Customer:
    row = billing.require(db, Customer, identifier)
    if row.status != "active" or not belongs_to(db, row, actor):
        raise HTTPException(404, "Service not found")
    return row


def owns_order(db: Session, actor: str, identifier: str) -> ShopOrder:
    row = billing.require(db, ShopOrder, identifier)
    if row.telegram_id != actor:
        raise HTTPException(404, "Order not found")
    return row


def total(row: ShopOrder) -> int:
    return row.list_toman - row.intro_toman - row.promo_toman


def status(row: ShopOrder) -> str:
    if row.status in PAYABLE and row.expires_at.replace(tzinfo=UTC) <= now():
        return "quote_expired" if row.status == "draft" else "expired"
    return row.status


def view(db: Session, row: ShopOrder, conf: Settings, *, owner: bool = False) -> dict[str, Any]:
    customer = db.get(Customer, row.customer_id) if row.customer_id else None
    username = row.reserved_username or (customer.mapping.upstream_username if customer else "")
    state = status(row)
    result = {
        "id": row.id,
        "status": state,
        "kind": row.kind,
        "username": username,
        "quota_gib": row.quota_gib,
        "list_toman": row.list_toman,
        "intro_toman": row.intro_toman,
        "promo_toman": row.promo_toman,
        "total_toman": total(row),
        "expires_at": billing.timestamp(row.expires_at),
    }
    if owner:
        result.update(
            receipt=row.receipt,
            receiving_account=row.receiving_account,
            can_approve=state in {"review", "applying"},
            manual_review=state == "applying" and row.retry_at is None,
        )
    elif state == "awaiting":
        if row.receiving_account != conf.checkout_receiving_account:
            raise HTTPException(409, "Receiving account changed. Contact support.")
        result.update(
            card=conf.checkout_card_number.get_secret_value(), owner=conf.checkout_card_owner
        )
    elif state == "applied" and customer and customer.status == "active":
        if belongs_to(db, customer, row.telegram_id):
            result["subscription_url"] = subscription(conf, customer)
    return result


def subscription(conf: Settings, customer: Customer) -> str | None:
    try:
        token = decrypt(conf, customer.token_encrypted, customer.token_hash)
    except ValueError:
        return None
    return conf.public_base_url + "/s/" + token


def eligible(db: Session, actor: str) -> bool:
    trial_customers = select(ShopOrder.customer_id).where(
        ShopOrder.kind == "trial", ShopOrder.customer_id.is_not(None)
    )
    existing_paid_service = db.scalar(
        select(
            exists().where(
                ShopService.telegram_id == actor, ShopService.customer_id.not_in(trial_customers)
            )
        )
    )
    return verified(db, actor) is None and not existing_paid_service


def intro_discount(db: Session, conf: Settings, actor: str, kind: str, price: int) -> int:
    if kind == "new" and conf.checkout_shop_intro_percent and eligible(db, actor):
        return price * conf.checkout_shop_intro_percent // 100
    return 0


def promo_discount(row: ShopOrder, percent: int) -> int:
    subtotal = row.list_toman - row.intro_toman
    return min(subtotal - 1, subtotal * percent // 100)


def wallet(db: Session, actor: str) -> int:
    """Net referral commission in toman, including later confirmed renewals and refunds."""
    refunds = (
        select(func.coalesce(func.sum(Refund.amount_minor), 0))
        .where(Refund.payment_id == Payment.id)
        .correlate(Payment)
        .scalar_subquery()
    )
    rows = db.scalars(
        select(Payment.amount_minor - refunds)
        .join(ShopService, ShopService.customer_id == Payment.customer_id)
        .join(ShopAccount, ShopService.telegram_id == ShopAccount.telegram_id)
        .where(ShopAccount.referrer_id == actor, Payment.status == "confirmed")
    )
    return sum(int(net) // 100 for net in rows)


def latest(db: Session, actor: str) -> ShopOrder | None:
    return db.scalar(
        select(ShopOrder)
        .where(ShopOrder.telegram_id == actor)
        .order_by(ShopOrder.created_at.desc(), ShopOrder.id.desc())
        .limit(1)
    )


def current(db: Session, actor: str) -> ShopOrder | None:
    return db.scalar(
        select(ShopOrder)
        .where(
            ShopOrder.telegram_id == actor,
            or_(
                ShopOrder.status.in_(("review", "applying")),
                ShopOrder.status.in_(PAYABLE) & (ShopOrder.expires_at > now()),
            ),
        )
        .order_by(ShopOrder.created_at.desc())
        .limit(1)
    )


def panel_call(app: FastAPI, operation: str, backend: str, username: str, **args: Any) -> Any:
    token = operator.APPLICATION.set(app)
    try:
        # Legacy sale activation returns no JSON and remains independently resumable.
        return asyncio.run(checkout.panel(operation, backend, username, **args))
    finally:
        operator.APPLICATION.reset(token)


def reserve(app: FastAPI, db: Session, body: Offer) -> ShopOrder:
    conf = settings(app)
    billing.require(db, ShopAccount, body.telegram_id)
    if existing := current(db, body.telegram_id):
        return existing
    trial = body.kind == "trial"
    quota = 1 if trial else body.quota_gib
    price = 0 if trial else conf.checkout_shop_plans.get(quota)
    if price is None:
        raise HTTPException(422, "Plan is unavailable")
    backend, customer_id, username, upstream_username = conf.checkout_shop_backend, None, None, None
    expired_draft = (ShopOrder.status == "draft") & (ShopOrder.expires_at <= now())
    if body.kind == "renew":
        customer = owned(db, body.telegram_id, body.service or "")
        backend, upstream_username = checkout.customer_panel(customer)
        customer_id = customer.id
        db.rollback()
        old = panel_call(app, "checkout-read", backend, upstream_username)
        checkout.renewal_target(old, quota * checkout.GIB, int(now().timestamp()))
    else:
        prefix = "trial" if trial else body.username
        if not prefix:
            raise HTTPException(422, "Choose a username")
        candidates = [f"{prefix.lower()}{secrets.randbelow(100_000):05d}" for _ in range(8)]
        occupied = set(
            db.scalars(
                select(ShopOrder.reserved_username).where(
                    ShopOrder.backend_id == backend,
                    ShopOrder.reserved_username.in_(candidates),
                    ~expired_draft,
                )
            )
        )
        occupied.update(
            db.scalars(
                select(Registration.upstream_username).where(
                    Registration.backend_id == backend,
                    Registration.upstream_username.in_(candidates),
                )
            )
        )
        db.rollback()
        for candidate in candidates:
            if (
                candidate not in occupied
                and panel_call(app, "shop-username-available", backend, candidate)["available"]
            ):
                username = candidate
                break
        if username is None:
            raise HTTPException(409, "Choose another username")
    begin_business_write(db)
    if existing := current(db, body.telegram_id):
        return existing
    if trial and db.scalar(
        select(
            exists().where(
                ShopOrder.telegram_id == body.telegram_id,
                ShopOrder.kind == "trial",
                ShopOrder.approved_at.is_not(None),
            )
        )
    ):
        raise HTTPException(409, "Trial already used")
    source = billing.require(db, Backend, backend)
    if source.provider != "marzban":
        raise HTTPException(409, "Shop requires a Marzban backend")
    if username:
        db.execute(
            update(ShopOrder)
            .where(
                ShopOrder.backend_id == backend,
                ShopOrder.reserved_username == username,
                expired_draft,
            )
            .values(reserved_username=None)
        )
    if customer_id:
        customer = owned(db, body.telegram_id, customer_id)
        if checkout.open_order(db, customer_id):
            raise HTTPException(409, "Resolve the previous checkout before renewing")
        if checkout.customer_panel(customer) != (backend, upstream_username):
            raise HTTPException(409, "Service mapping changed. Start a fresh order.")
    row = ShopOrder(
        id=str(uuid4()),
        telegram_id=body.telegram_id,
        customer_id=customer_id,
        backend_id=backend,
        reserved_username=username,
        kind=body.kind,
        quota_gib=quota,
        status="draft",
        list_toman=price,
        intro_toman=intro_discount(db, conf, body.telegram_id, body.kind, price),
        promo_toman=0,
        receiving_account=conf.checkout_receiving_account,
        expires_at=now() + WINDOW,
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        raise HTTPException(409, "Username was just reserved. Try again.") from None
    return row


def apply_promo(db: Session, row: ShopOrder, code: str) -> None:
    if status(row) != "draft" or row.kind == "trial":
        raise HTTPException(409, "Discount requires an open quote")
    promo = db.get(ShopPromo, code.upper())
    if not promo or not promo.enabled:
        raise HTTPException(422, "Discount code unavailable")
    row.promo_code = promo.code
    row.promo_toman = promo_discount(row, promo.percent)
    db.commit()


def submit(db: Session, row: ShopOrder, proof: Proof) -> None:
    if (
        proof.text is not None
        and not proof.file_id
        and not proof.file_unique_id
        and not proof.file_size
    ):
        text = " ".join(proof.text.split())
        if len(text) < 4:
            raise HTTPException(422, "Enter the bank transfer details")
        receipt = {"text": text}
        fingerprint = "text:" + text.casefold()
    elif proof.text is None and proof.file_id and proof.file_unique_id and proof.file_size:
        receipt = {"file_id": proof.file_id}
        fingerprint = "photo:" + proof.file_unique_id
    else:
        raise HTTPException(422, "Send a text receipt or an image under 3 MB")
    digest = checkout.digest(fingerprint)
    if row.status == "review" and row.proof_digest == digest:
        return
    if row.status != "awaiting":
        raise HTTPException(409, "Order no longer accepts receipts")
    if row.kind == "renew":
        owned(db, row.telegram_id, row.customer_id or "")
    other = current(db, row.telegram_id)
    if other and other.id != row.id:
        raise HTTPException(409, "Contact support about this earlier transfer")
    row.receipt, row.proof_digest, row.status = receipt, digest, "review"
    try:
        db.commit()
    except IntegrityError:
        raise HTTPException(409, "This receipt was already submitted") from None


def record(db: Session, row: ShopOrder, conf: Settings) -> None:
    customer = owned(db, row.telegram_id, row.customer_id or "") if row.kind == "renew" else None
    if customer is None:
        username = row.reserved_username
        assert username is not None
        if db.get(Registration, (row.backend_id, username)):
            raise HTTPException(409, "Username now belongs to another account. Review the order.")
        customer, _ = register_customer(
            CustomerCreate(name=username, upstream_username=username, backend_id=row.backend_id),
            conf,
            db,
        )
        customer.status = "disabled"
        db.add(ShopService(customer_id=customer.id, telegram_id=row.telegram_id))
        row.customer_id = customer.id
    if row.kind != "trial":
        details = {
            "customer_id": customer.id,
            "amount": str(total(row)),
            "unit": "toman",
            "currency": "IRR",
        }
        purchase = billing.create_purchase(
            db,
            {
                **details,
                "description": "30-day Telegram subscription",
                "purchased_at": now(),
                "quota_bytes": row.quota_gib * checkout.GIB,
                "duration_days": 30,
            },
        )
        payment = billing.create_payment(
            db,
            {
                **details,
                "receiving_account": row.receiving_account,
                "received_at": now(),
                "notes": "Bank transfer verified by owner. Recorded time is approval time.",
            },
        )
        billing.payment_action(db, payment["id"], "confirm", {})
        billing.payment_action(
            db,
            payment["id"],
            "allocate",
            {
                "purchase_id": purchase["id"],
                "amount": str(total(row) * 10),
            },
        )
        row.payment_id = payment["id"]
    if row.kind == "renew":
        row.plan = {"username": customer.mapping.upstream_username}
    row.approved_at, row.status = now(), "applying"
    row.retry_at = now() + timedelta(seconds=30)
    db.commit()


def fulfill(app: FastAPI, identifier: str, *, trial_actor: str | None = None) -> dict[str, Any]:
    conf = settings(app)
    sessions = app.state.sessions
    with checkout.APPLY_LOCK:
        with sessions() as db:
            row = billing.require(db, ShopOrder, identifier)
            trial = row.kind == "trial"
            if trial != (trial_actor is not None) or (trial and row.telegram_id != trial_actor):
                raise HTTPException(404, "Order not found")
            if row.status == "applied":
                return view(db, row, conf, owner=not trial)
            if row.status != "applying":
                required = "draft" if trial else "review"
                if status(row) != required:
                    raise HTTPException(409, "Order is unavailable for approval")
                if row.reserved_username:
                    backend, username = row.backend_id, row.reserved_username
                    db.rollback()
                    try:
                        available = panel_call(app, "shop-username-available", backend, username)[
                            "available"
                        ]
                    except PANEL_ERRORS:
                        raise HTTPException(503, "Panel unavailable. Retry approval.") from None
                    if not available:
                        raise HTTPException(
                            409, "Username now exists in Marzban. Review the order."
                        )
                begin_business_write(db)
                db.refresh(row)
                if status(row) != required:
                    raise HTTPException(409, "Order changed. Review it again.")
                record(db, row, conf)
            customer = billing.require(db, Customer, row.customer_id or "")
            backend, username = customer.mapping.backend_id, customer.mapping.upstream_username
            expected_username = row.reserved_username or (row.plan or {}).get("username")
            if row.backend_id != backend or expected_username != username:
                raise HTTPException(409, "Service mapping changed. Review the order.")
            if customer.status != ("active" if row.kind == "renew" else "disabled"):
                raise HTTPException(409, "Service status changed. Review the order.")
            quota, plan = row.quota_gib * checkout.GIB, row.plan
            assert row.approved_at is not None
            approved = int(row.approved_at.replace(tzinfo=UTC).timestamp())
            days = 1 if trial else 30
            new = row.kind != "renew"
            pending = view(db, row, conf, owner=not trial)
        try:
            if new:
                panel_call(
                    app,
                    "sale-activate",
                    backend,
                    username,
                    sale_id=identifier,
                    quota_bytes=quota,
                    days=days,
                    expires_at=approved + days * 86400,
                    inbounds="default",
                )
            else:
                assert plan is not None
                if "target" not in plan:
                    old = panel_call(app, "checkout-read", backend, username)
                    target = checkout.renewal_target(old, quota, approved)
                    plan.update(target=target, previous={key: old[key] for key in target})
                    with sessions() as db:
                        begin_business_write(db)
                        billing.require(db, ShopOrder, identifier).plan = plan
                        db.commit()
                if not panel_call(app, "checkout-write", backend, username, plan=plan)["applied"]:
                    set_retry(sessions, identifier, None)
                    return {**pending, "manual_review": True}
        except operator.OperatorError:
            set_retry(sessions, identifier, None)
            return {**pending, "manual_review": True}
        except (UpstreamError, TimeoutError, PermissionError):
            set_retry(sessions, identifier, now() + timedelta(minutes=2))
            return {**pending, "retry": True}
        except HTTPException as error:
            if error.status_code != 409:
                raise
            set_retry(sessions, identifier, None)
            return {**pending, "manual_review": True}
        with sessions() as db:
            begin_business_write(db)
            row = billing.require(db, ShopOrder, identifier)
            customer = billing.require(db, Customer, row.customer_id or "")
            expected_status = "disabled" if new else "active"
            if customer.status != expected_status:
                row.retry_at = None
                db.commit()
                return {**pending, "manual_review": True}
            if new:
                customer.status = "active"
            row.status, row.receipt, row.retry_at = "applied", None, None
            db.commit()
            return view(db, row, conf, owner=not trial)


def set_retry(sessions: sessionmaker[Session], identifier: str, due: datetime | None) -> None:
    with sessions.begin() as db:
        begin_business_write(db)
        row = billing.require(db, ShopOrder, identifier)
        if row.status == "applying":
            row.retry_at = due


def retry_one(app: FastAPI) -> None:
    sessions = app.state.sessions
    with sessions() as db:
        row = db.scalar(
            select(ShopOrder)
            .where(ShopOrder.status == "applying", ShopOrder.retry_at <= now())
            .order_by(ShopOrder.retry_at)
            .limit(1)
        )
        if row is None:
            return
        identifier, actor = row.id, row.telegram_id if row.kind == "trial" else None
    try:
        fulfill(app, identifier, trial_actor=actor)
    except HTTPException as error:
        set_retry(
            sessions, identifier, None if error.status_code == 409 else now() + timedelta(minutes=2)
        )
        logging.warning("Checkout delivery needs attention (%d)", error.status_code)


async def retry_deliveries(app: FastAPI) -> None:
    while True:
        await asyncio.sleep(30)
        try:
            await asyncio.to_thread(retry_one, app)
        except Exception as error:
            logging.warning("Checkout delivery scheduler failed: %s", type(error).__name__)
