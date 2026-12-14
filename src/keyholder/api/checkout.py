"""Customer bot routes with a dedicated credential and owner workflow operations."""

import hashlib
import hmac
from datetime import timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from keyholder import admin_operations as operator
from keyholder import billing, checkout, shop
from keyholder.api.dependencies import DB, bearer
from keyholder.billing_models import Payment
from keyholder.checkout import (
    Actor,
    ApproveInput,
    LanguageInput,
    LinkInput,
    OrderIdentity,
    OrderInput,
)
from keyholder.checkout_models import CheckoutOrder, ShopOrder
from keyholder.config import Settings
from keyholder.db import begin_business_write
from keyholder.models import now


def authenticate(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    expected = request.app.state.settings.checkout_key.get_secret_value()
    supplied = credentials.credentials if credentials else ""
    if not expected or not hmac.compare_digest(
        hashlib.sha256(expected.encode()).digest(), hashlib.sha256(supplied.encode()).digest()
    ):
        raise HTTPException(401, "Unauthorized")


router = APIRouter(prefix="/checkout", dependencies=[Depends(authenticate)])
ActorPath = Annotated[str, Path(pattern=r"^[1-9][0-9]{0,15}$", max_length=16)]


class ScreenInput(Actor):
    message_id: int = Field(gt=0, le=2**52 - 1)


class NoticeInput(BaseModel):
    notice_id: UUID
    sent: StrictBool


@router.post("/link")
def link(body: LinkInput, db: DB) -> dict[str, bool]:
    checkout.redeem(db, body)
    return {"linked": True}


@router.post("/language")
def language(body: LanguageInput, db: DB) -> dict[str, bool]:
    begin_business_write(db)
    customer = checkout.linked(db, body.telegram_id)
    customer.checkout_language = body.language
    db.commit()
    return {"saved": True}


@router.get("/session/{telegram_id}")
def session(telegram_id: ActorPath, request: Request, db: DB) -> dict[str, Any]:
    conf = checkout.settings(request.app)
    customer = checkout.linked(db, telegram_id)
    order = checkout.open_order(db, customer.id)
    last = order or db.scalar(
        select(CheckoutOrder)
        .join(Payment)
        .where(Payment.customer_id == customer.id)
        .order_by(Payment.created_at.desc())
        .limit(1)
    )
    return {
        "language": customer.checkout_language,
        "message_id": customer.checkout_message_id,
        "price_toman": conf.checkout_price_toman_per_gib,
        "quotas": conf.checkout_quota_gib,
        "order": checkout.view(db, last) if last else None,
    }


@router.post("/screen")
def screen(body: ScreenInput, db: DB) -> dict[str, bool]:
    begin_business_write(db)
    customer = checkout.linked(db, body.telegram_id)
    customer.checkout_message_id = body.message_id
    db.commit()
    return {"saved": True}


@router.post("/orders")
def create(body: OrderInput, request: Request, db: DB) -> dict[str, Any]:
    conf = checkout.settings(request.app)
    if conf.checkout_shop_plans:
        raise HTTPException(409, "Use the self-service shop for new orders")
    if not conf.checkout_price_toman_per_gib:
        raise HTTPException(409, "New checkout orders are paused")
    expected = checkout.check_offer(request.app, db, body)
    order = checkout.create(db, body, conf, expected)
    return present_payment(order, conf)


def present_payment(order: dict[str, Any], conf: Settings) -> dict[str, Any]:
    if order["status"] == "awaiting":
        order.update(
            card=conf.checkout_card_number.get_secret_value(), owner=conf.checkout_card_owner
        )
    return order


@router.get("/orders/{identifier}/{telegram_id}")
def show(identifier: UUID, telegram_id: ActorPath, request: Request, db: DB) -> dict[str, Any]:
    conf = checkout.settings(request.app)
    order = checkout.order_for(db, telegram_id, identifier)
    payment = billing.require(db, Payment, order.payment_id)
    if (
        checkout.effective_status(order) == "awaiting"
        and payment.receiving_account != conf.checkout_receiving_account
    ):
        raise HTTPException(409, "Receiving account changed. Contact the owner.")
    return present_payment(checkout.view(db, order), conf)


@router.post("/orders/{identifier}/cancel")
def cancel(identifier: UUID, body: Actor, db: DB) -> dict[str, Any]:
    begin_business_write(db)
    order = checkout.order_for(db, body.telegram_id, identifier)
    if order.status != "awaiting":
        raise HTTPException(409, "Ask the owner to resolve this order")
    return checkout.cancel(db, order)


@router.post("/orders/{identifier}/paid")
def paid(identifier: UUID, body: Actor, db: DB) -> dict[str, Any]:
    begin_business_write(db)
    order = checkout.order_for(db, body.telegram_id, identifier)
    if order.status == "awaiting":
        payment = billing.require(db, Payment, order.payment_id)
        current = checkout.open_order(db, payment.customer_id)
        if current and current.payment_id != order.payment_id:
            raise HTTPException(409, "Contact the owner about your earlier invoice")
        order.status = "review"
        checkout.queue(db, order, "admin", "review")
        db.commit()
    if order.status == "cancelled":
        raise HTTPException(409, "This invoice is cancelled. Contact the owner if you paid.")
    return checkout.view(db, order)


@router.get("/notices")
def customer_notices(db: DB) -> list[dict[str, Any]]:
    return checkout.notify_pending(db, "customer")


@router.post("/notices")
def customer_ack(body: NoticeInput, db: DB) -> dict[str, bool]:
    return checkout.notice_result(db, body.notice_id, "customer", body.sent)


def admin_checkout(operation: str, args: dict[str, Any]) -> Any:
    app = operator.APPLICATION.get()
    assert app is not None
    conf = checkout.settings(app)
    result = admin_shop(app, operation, args, conf)
    if result is not None:
        return result
    if operation == "checkout-approve-tap":
        return checkout.approve(app, OrderIdentity.model_validate(args))
    if operation == "checkout-approve":
        return checkout.approve(app, ApproveInput.model_validate(args))
    if operation in {"checkout-invite", "checkout-unlink"}:
        customer_id = operator.resolve(args["customer"])["id"]
        with app.state.sessions() as db:
            if operation == "checkout-unlink":
                return checkout.unlink(db, customer_id)
            return checkout.issue_invite(db, customer_id, conf)
    with app.state.sessions() as db:
        if operation == "checkout-notice-result":
            body = NoticeInput.model_validate(args)
            return checkout.notice_result(db, body.notice_id, "admin", body.sent)
        if operation == "checkout-cancel":
            invoice = OrderIdentity.model_validate(args)
            begin_business_write(db)
            order = billing.require(db, CheckoutOrder, str(invoice.order_id))
            return checkout.cancel(db, order, owner=True)
        if operation == "checkout-show":
            row = billing.require(db, CheckoutOrder, str(UUID(args["order_id"])))
            return checkout.view(db, row, detail=True)
    raise ValueError("Invalid checkout operation")


def legacy_orders(db: Session) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(CheckoutOrder)
        .join(Payment)
        .where(
            or_(
                CheckoutOrder.status.in_(("review", "applying")),
                (CheckoutOrder.status == "awaiting")
                & (CheckoutOrder.expires_at > now() - checkout.REUSE_DELAY),
            )
        )
        .order_by(Payment.created_at.desc())
        .limit(20)
    ).all()
    return [checkout.view(db, row, detail=True) for row in rows]


def admin_shop(app: Any, operation: str, args: dict[str, Any], conf: Settings) -> Any:
    from keyholder.api.shop import promos

    with app.state.sessions() as db:
        if operation == "checkout-promos":
            return promos(db, {k: v for k, v in args.items() if k != "backend_id"})
        if operation in {"checkout-notices", "checkout-list"}:
            query = select(ShopOrder).where(
                ShopOrder.kind != "trial", ShopOrder.status.in_(("review", "applying"))
            )
            if operation == "checkout-notices":
                query = query.where(
                    ShopOrder.owner_notified_at.is_(None),
                    ShopOrder.status == "review",
                    or_(
                        ShopOrder.owner_notice_retry_at.is_(None),
                        ShopOrder.owner_notice_retry_at <= now(),
                    ),
                )
            rows = db.scalars(query.order_by(ShopOrder.created_at).limit(20))
            data = [shop.view(db, row, conf, owner=True) for row in rows]
            if operation == "checkout-notices":
                return [{"notice_id": row["id"], **row} for row in data] + checkout.notify_pending(
                    db, "admin"
                )
            return data + legacy_orders(db)
        identifier = args.get("notice_id" if operation == "checkout-notice-result" else "order_id")
        if not identifier:
            return None
        row = db.get(ShopOrder, str(UUID(identifier)))
        if not row:
            return None
        if operation == "checkout-notice-result":
            if NoticeInput.model_validate(args).sent:
                row.owner_notified_at = now()
            else:
                row.owner_notice_retry_at = now() + timedelta(minutes=2)
            db.commit()
            return {"acknowledged": True}
        if operation == "checkout-show":
            return shop.view(db, row, conf, owner=True)
        if operation == "checkout-cancel":
            begin_business_write(db)
            db.refresh(row)
            if row.status == "cancelled":
                return shop.view(db, row, conf, owner=True)
            if row.status not in (*shop.PAYABLE, "review"):
                raise HTTPException(409, "Order can no longer be cancelled")
            if row.status == "draft":
                row.reserved_username = None
            row.status, row.receipt = "cancelled", None
            db.commit()
            return shop.view(db, row, conf, owner=True)
    if operation == "checkout-approve-tap":
        return shop.fulfill(app, str(identifier))
    if operation == "checkout-approve":
        raise HTTPException(409, "Open the order in the management bot and tap Approve payment")
    return None
