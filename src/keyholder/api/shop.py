"""Private Telegram shop transport."""

from datetime import timedelta
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StrictBool, ValidationError
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from keyholder import billing, checkout, shop
from keyholder.api.checkout import ActorPath, ScreenInput, authenticate
from keyholder.api.dependencies import DB
from keyholder.checkout_models import ShopAccount, ShopOrder, ShopPromo
from keyholder.db import begin_business_write
from keyholder.models import now


async def limit_customer(request: Request) -> None:
    actor = request.path_params.get("actor")
    if actor is None and request.method == "POST":
        try:
            actor = checkout.Actor.model_validate(await request.json()).telegram_id
        except (ValidationError, ValueError):
            return  # The route validates the request body.
    elif actor is not None:
        try:
            actor = checkout.Actor(telegram_id=actor).telegram_id
        except ValidationError:
            return
    if actor is not None and not request.app.state.limiter.allow("shop:" + actor):
        raise HTTPException(429, "Rate limit exceeded", headers={"Retry-After": "60"})


router = APIRouter(prefix="/checkout/shop", dependencies=[Depends(authenticate)])
customer_routes = APIRouter(dependencies=[Depends(limit_customer)])


class PromoCode(BaseModel):
    code: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,32}$")


class PromoInput(checkout.Actor, PromoCode):
    pass


@customer_routes.post("/start")
def start(body: shop.Start, request: Request, db: DB) -> dict[str, bool]:
    checkout.settings(request.app)
    shop.start(db, body)
    return {"saved": True}


@customer_routes.get("/session/{actor}")
def session(actor: ActorPath, request: Request, db: DB) -> dict[str, Any]:
    conf = checkout.settings(request.app)
    account = db.get(ShopAccount, actor)
    order = shop.current(db, actor) or shop.latest(db, actor)
    return {
        "language": account.language if account else None,
        "message_id": account.message_id if account else None,
        "order": shop.view(db, order, conf) if order else None,
        "plans": conf.checkout_shop_plans,
        "intro_percent": conf.checkout_shop_intro_percent if shop.eligible(db, actor) else 0,
    }


@customer_routes.post("/screen")
def screen(body: ScreenInput, request: Request, db: DB) -> dict[str, bool]:
    checkout.settings(request.app)
    billing.require(db, ShopAccount, body.telegram_id).message_id = body.message_id
    db.commit()
    return {"saved": True}


@customer_routes.get("/services/{actor}")
def services(actor: ActorPath, request: Request, db: DB) -> list[dict[str, str | None]]:
    conf = checkout.settings(request.app)
    return [
        {
            "id": row.id,
            "username": row.mapping.upstream_username,
            "url": shop.subscription(conf, row),
        }
        for row in shop.services(db, actor)
    ]


@customer_routes.get("/wallet/{actor}")
def wallet(actor: ActorPath, request: Request, db: DB) -> dict[str, Any]:
    conf = checkout.settings(request.app)
    account = billing.require(db, ShopAccount, actor)
    return {
        "toman": shop.wallet(db, actor),
        "invite": f"https://t.me/{conf.checkout_bot_username}?start=ref_{account.referral_code}",
    }


@customer_routes.post("/orders")
def reserve(body: shop.Offer, request: Request, db: DB) -> dict[str, Any]:
    conf = checkout.settings(request.app)
    try:
        row = shop.reserve(request.app, db, body)
    except shop.PANEL_ERRORS:
        raise HTTPException(503, "Panel unavailable. Try again.") from None
    return shop.view(db, row, conf)


@customer_routes.post("/orders/{identifier}/promo")
def promo(identifier: UUID, body: PromoInput, request: Request, db: DB) -> dict[str, Any]:
    conf = checkout.settings(request.app)
    begin_business_write(db)
    row = shop.owns_order(db, body.telegram_id, str(identifier))
    shop.apply_promo(db, row, body.code)
    return shop.view(db, row, conf)


@customer_routes.post("/orders/{identifier}/issue")
def issue(identifier: UUID, body: checkout.Actor, request: Request, db: DB) -> dict[str, Any]:
    conf = checkout.settings(request.app)
    begin_business_write(db)
    row = shop.owns_order(db, body.telegram_id, str(identifier))
    if row.kind == "trial" or shop.status(row) not in shop.PAYABLE:
        raise HTTPException(409, "Order cannot be issued")
    if row.status == "draft":
        if row.list_toman != conf.checkout_shop_plans.get(row.quota_gib):
            raise HTTPException(409, "Price changed. Start a fresh order.")
        expected = shop.intro_discount(db, conf, row.telegram_id, row.kind, row.list_toman)
        if row.intro_toman != expected:
            raise HTTPException(409, "First-order discount changed. Start a fresh order.")
        if row.promo_code:
            offer = db.get(ShopPromo, row.promo_code)
            if (
                not offer
                or not offer.enabled
                or row.promo_toman != shop.promo_discount(row, offer.percent)
            ):
                raise HTTPException(409, "Discount changed. Request a fresh quote.")
        if row.kind == "renew":
            customer = shop.owned(db, body.telegram_id, row.customer_id or "")
            if checkout.customer_panel(customer)[0] != row.backend_id:
                raise HTTPException(409, "Service mapping changed. Start a fresh order.")
        row.status, row.expires_at = "awaiting", now() + shop.WINDOW
        row.receiving_account = conf.checkout_receiving_account
        db.commit()
    return shop.view(db, row, conf)


@customer_routes.post("/orders/{identifier}/trial")
def trial(identifier: UUID, body: checkout.Actor, request: Request) -> dict[str, Any]:
    return shop.fulfill(request.app, str(identifier), trial_actor=body.telegram_id)


@customer_routes.post("/orders/{identifier}/receipt")
def receipt(identifier: UUID, body: shop.Proof, request: Request, db: DB) -> dict[str, Any]:
    conf = checkout.settings(request.app)
    begin_business_write(db)
    row = shop.owns_order(db, body.telegram_id, str(identifier))
    shop.submit(db, row, body)
    return shop.view(db, row, conf)


@customer_routes.post("/orders/{identifier}/cancel")
def cancel(identifier: UUID, body: checkout.Actor, request: Request, db: DB) -> dict[str, Any]:
    conf = checkout.settings(request.app)
    begin_business_write(db)
    row = shop.owns_order(db, body.telegram_id, str(identifier))
    if row.status not in shop.PAYABLE:
        raise HTTPException(409, "Ask support to resolve this order")
    if row.status == "draft":
        row.reserved_username = None
    row.status = "cancelled"
    db.commit()
    return shop.view(db, row, conf)


router.include_router(customer_routes)


@router.get("/notices")
def notices(request: Request, db: DB) -> list[dict[str, Any]]:
    conf = checkout.settings(request.app)
    return [
        {**shop.view(db, row, conf), "telegram_id": row.telegram_id}
        for row in db.scalars(
            select(ShopOrder)
            .where(
                ShopOrder.status.in_(("applied", "cancelled")),
                ShopOrder.customer_notified_at.is_(None),
                or_(
                    ShopOrder.customer_notice_retry_at.is_(None),
                    ShopOrder.customer_notice_retry_at <= now(),
                ),
                ShopOrder.approved_at.is_not(None) | ShopOrder.proof_digest.is_not(None),
            )
            .order_by(ShopOrder.created_at)
            .limit(10)
        )
    ]


class CustomerNoticeResult(checkout.Actor):
    sent: StrictBool = True


@router.post("/notices/{identifier}")
def ack(identifier: UUID, body: CustomerNoticeResult, request: Request, db: DB) -> dict[str, bool]:
    checkout.settings(request.app)
    row = shop.owns_order(db, body.telegram_id, str(identifier))
    if body.sent:
        row.customer_notified_at = now()
    else:
        row.customer_notice_retry_at = now() + timedelta(minutes=2)
    db.commit()
    return {"saved": True}


def promos(db: Session, args: dict[str, Any]) -> Any:
    if not args:
        return [
            {"code": row.code, "percent": row.percent, "enabled": row.enabled}
            for row in db.scalars(select(ShopPromo).order_by(ShopPromo.code))
        ]
    body = PromoCode.model_validate(args)
    begin_business_write(db)
    code = body.code.upper()
    row = db.get(ShopPromo, code)
    if "percent" in args:
        percent = args["percent"]
        if type(percent) is not int or not 1 <= percent <= 99:
            raise HTTPException(422, "Use a discount from 1 to 99 percent")
        if row is None:
            row = ShopPromo(code=code, percent=percent, enabled=True)
            db.add(row)
        row.percent, row.enabled = percent, True
    else:
        row = billing.require(db, ShopPromo, code)
        row.enabled = False
    db.commit()
    return {"code": code, "percent": row.percent, "enabled": row.enabled}
