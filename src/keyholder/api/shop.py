"""Private Telegram shop transport."""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from keyholder import billing, checkout, shop
from keyholder.api.checkout import ActorPath, ScreenInput, authenticate
from keyholder.api.dependencies import DB
from keyholder.checkout_models import ShopAccount, ShopOrder, ShopPromo
from keyholder.db import begin_business_write
from keyholder.models import now

router = APIRouter(prefix="/checkout/shop", dependencies=[Depends(authenticate)])


class PromoInput(checkout.Actor):
    code: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,32}$")


@router.post("/start")
def start(body: shop.Start, request: Request, db: DB) -> dict[str, bool]:
    shop.settings(request.app)
    shop.start(db, body)
    return {"saved": True}


@router.get("/session/{actor}")
def session(actor: ActorPath, request: Request, db: DB) -> dict[str, Any]:
    conf = shop.settings(request.app)
    account = db.get(ShopAccount, actor)
    order = shop.current(db, actor) or shop.latest(db, actor)
    return {
        "language": account.language if account else None,
        "message_id": account.message_id if account else None,
        "order": shop.view(db, order, conf) if order else None,
        "plans": conf.checkout_shop_plans,
        "intro_percent": conf.checkout_shop_intro_percent if shop.eligible(db, actor) else 0,
    }


@router.post("/screen")
def screen(body: ScreenInput, request: Request, db: DB) -> dict[str, bool]:
    shop.settings(request.app)
    billing.require(db, ShopAccount, body.telegram_id).message_id = body.message_id
    db.commit()
    return {"saved": True}


@router.get("/services/{actor}")
def services(actor: ActorPath, request: Request, db: DB) -> list[dict[str, str | None]]:
    conf = shop.settings(request.app)
    return [
        {
            "id": row.id,
            "username": row.mapping.upstream_username,
            "url": shop.subscription(conf, row),
        }
        for row in shop.services(db, actor)
    ]


@router.get("/wallet/{actor}")
def wallet(actor: ActorPath, request: Request, db: DB) -> dict[str, Any]:
    conf = shop.settings(request.app)
    account = billing.require(db, ShopAccount, actor)
    return {
        "toman": shop.wallet(db, actor),
        "invite": f"https://t.me/{conf.checkout_bot_username}?start=ref_{account.referral_code}",
    }


@router.post("/orders")
def reserve(body: shop.Offer, request: Request, db: DB) -> dict[str, Any]:
    conf = shop.settings(request.app)
    try:
        row = shop.reserve(request.app, db, body)
    except shop.PANEL_ERRORS:
        raise HTTPException(503, "Panel unavailable. Try again.") from None
    return shop.view(db, row, conf)


@router.post("/orders/{identifier}/promo")
def promo(identifier: UUID, body: PromoInput, request: Request, db: DB) -> dict[str, Any]:
    conf = shop.settings(request.app)
    begin_business_write(db)
    row = shop.owns_order(db, body.telegram_id, str(identifier))
    shop.apply_promo(db, row, body.code)
    return shop.view(db, row, conf)


@router.post("/orders/{identifier}/issue")
def issue(identifier: UUID, body: checkout.Actor, request: Request, db: DB) -> dict[str, Any]:
    conf = shop.settings(request.app)
    begin_business_write(db)
    row = shop.owns_order(db, body.telegram_id, str(identifier))
    if row.kind == "trial" or shop.status(row) not in shop.PAYABLE:
        raise HTTPException(409, "Order cannot be issued")
    if row.status == "draft":
        if row.list_toman != conf.checkout_shop_plans.get(row.quota_gib):
            raise HTTPException(409, "Price changed. Start a fresh order.")
        expected = (
            row.list_toman * conf.checkout_shop_intro_percent // 100
            if (row.kind == "new" and shop.eligible(db, row.telegram_id))
            else 0
        )
        if row.intro_toman != expected:
            raise HTTPException(409, "First-order discount changed. Start a fresh order.")
        if row.promo_code:
            offer = db.get(ShopPromo, row.promo_code)
            remaining = row.list_toman - row.intro_toman
            if (
                not offer
                or not offer.enabled
                or row.promo_toman != min(remaining - 1, remaining * offer.percent // 100)
            ):
                raise HTTPException(409, "Discount changed. Request a fresh quote.")
        row.status, row.expires_at = "awaiting", now() + shop.WINDOW
        row.receiving_account = conf.checkout_receiving_account
        db.commit()
    return shop.view(db, row, conf)


@router.post("/orders/{identifier}/trial")
def trial(identifier: UUID, body: checkout.Actor, request: Request) -> dict[str, Any]:
    return shop.fulfill(request.app, str(identifier), trial_actor=body.telegram_id)


@router.post("/orders/{identifier}/receipt")
def receipt(identifier: UUID, body: shop.Proof, request: Request, db: DB) -> dict[str, Any]:
    conf = shop.settings(request.app)
    begin_business_write(db)
    row = shop.owns_order(db, body.telegram_id, str(identifier))
    shop.submit(db, row, body)
    return shop.view(db, row, conf)


@router.post("/orders/{identifier}/cancel")
def cancel(identifier: UUID, body: checkout.Actor, request: Request, db: DB) -> dict[str, Any]:
    conf = shop.settings(request.app)
    begin_business_write(db)
    row = shop.owns_order(db, body.telegram_id, str(identifier))
    if row.status not in shop.PAYABLE:
        raise HTTPException(409, "Ask support to resolve this order")
    row.status = "cancelled"
    db.commit()
    return shop.view(db, row, conf)


@router.get("/notices")
def notices(request: Request, db: DB) -> list[dict[str, Any]]:
    conf = shop.settings(request.app)
    return [
        {**shop.view(db, row, conf), "telegram_id": row.telegram_id}
        for row in db.scalars(
            select(ShopOrder)
            .where(
                ShopOrder.status.in_(("applied", "cancelled")),
                ShopOrder.customer_notified_at.is_(None),
                ShopOrder.approved_at.is_not(None) | ShopOrder.proof_digest.is_not(None),
            )
            .order_by(ShopOrder.created_at)
            .limit(10)
        )
    ]


@router.post("/notices/{identifier}")
def ack(identifier: UUID, body: checkout.Actor, request: Request, db: DB) -> dict[str, bool]:
    shop.settings(request.app)
    row = shop.owns_order(db, body.telegram_id, str(identifier))
    row.customer_notified_at = now()
    db.commit()
    return {"saved": True}


def promos(db: Session, args: dict[str, Any]) -> Any:
    if not args:
        return [
            {"code": row.code, "percent": row.percent, "enabled": row.enabled}
            for row in db.scalars(select(ShopPromo).order_by(ShopPromo.code))
        ]
    body = PromoInput(telegram_id="1", code=args["code"])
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
