"""Record a verified sale atomically and resume new-account delivery independently."""

import asyncio
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from keyholder import admin_operations as operator
from keyholder import billing
from keyholder.api.admin import register_customer
from keyholder.backends.base import UpstreamError
from keyholder.billing_models import BillingAction, Payment, Purchase
from keyholder.billing_schemas import Amount, BankPaymentInput, PaymentInput, PurchaseInput
from keyholder.db import begin_business_write
from keyholder.models import Backend, Customer, Registration, now
from keyholder.schemas import CustomerCreate
from keyholder.vault import decrypt


class SaleInput(BankPaymentInput):
    customer: str
    name: str | None = None
    phone: str | None = None
    telegram: str | None = None
    referrer: str | None = None
    inbounds: str = Field(default="default", max_length=500)
    quota: Amount
    days: Annotated[int, Field(ge=1, le=36500)]
    received: Amount | None = None
    description: str = Field(default="Subscription", min_length=1, max_length=1000)
    confirmed: Literal[True]
    key: UUID


def _record(db: Session, sale: SaleInput, new: bool, backend: str) -> dict[str, Any]:
    quota = Decimal(sale.quota) * 1024**3
    price = billing.minor(sale.amount, sale.currency, sale.unit)
    received = billing.minor(sale.received or sale.amount, sale.currency, sale.unit)
    if not 1 <= quota <= 2**63 - 1:
        raise HTTPException(422, "Quota is outside the supported range")
    if not price or not received or (new and received < price):
        raise HTTPException(422, "Amounts must be positive and a new account requires full payment")
    if new:
        app = operator.APPLICATION.get()
        assert app is not None
        source = db.get(Backend, backend)
        if not source or source.provider != "marzban" or backend not in app.state.backends:
            raise HTTPException(
                422, "A registered Marzban backend is required to create an account"
            )
        customer_input = CustomerCreate(
            backend_id=backend,
            upstream_username=sale.customer,
            name=sale.name or sale.customer,
            phone=sale.phone,
            telegram=sale.telegram,
        )
        if db.get(Registration, (backend, sale.customer)):
            raise HTTPException(
                409, "Customer already registered. Use sale record for an existing customer."
            )
        customer, _ = register_customer(customer_input, app.state.settings, db)
        customer.status = "disabled"
        db.flush()
        cid = customer.id
    else:
        if sale.name or sale.phone or sale.telegram or "inbounds" in sale.model_fields_set:
            raise HTTPException(422, "Account setup options apply only to new customers")
        cid = sale.customer
    purchase = billing.create_purchase(
        db,
        PurchaseInput(
            customer_id=cid,
            description=sale.description,
            amount=sale.amount,
            unit=sale.unit,
            quota_bytes=int(quota),
            duration_days=sale.days,
        ).model_dump(),
    )
    payment = billing.create_payment(
        db,
        PaymentInput(
            customer_id=cid,
            amount=sale.received or sale.amount,
            unit=sale.unit,
            receiving_account=sale.receiving_account,
            reference=sale.reference,
            received_at=sale.received_at,
            notes=sale.notes,
        ).model_dump(),
    )
    billing.payment_action(db, payment["id"], "confirm", {})
    billing.payment_action(
        db,
        payment["id"],
        "allocate",
        {
            "purchase_id": purchase["id"],
            "amount": str(min(price, received)),
        },
    )
    if sale.referrer:
        billing.create_referral(
            db, {"customer_id": cid, "referrer_id": sale.referrer, "introduced_at": now()}
        )
    return {"purchase_id": purchase["id"], "payment_id": payment["id"]}


def _status(db: Session, action: BillingAction) -> dict[str, Any]:
    purchase = billing.require(db, Purchase, action.result["purchase_id"])
    payment = billing.require(db, Payment, action.result["payment_id"])
    # The completion marker only records fulfillment. Current panel state may change later.
    complete = db.get(BillingAction, "fulfilled:" + action.key) is not None
    view = billing.payment_view(db, payment)
    return {
        "sale_id": action.key,
        **action.result,
        "customer_id": purchase.customer_id,
        "status": ("activated" if complete else "activation_pending")
        if action.operation == "sale-new"
        else "recorded",
        "currency": purchase.currency,
        "price": billing.money(purchase.price_minor, purchase.currency),
        "outstanding": billing.purchase_view(db, purchase)["outstanding"],
        "unallocated": view["unallocated"],
        "payment_status": payment.status,
    }


def _delivery(app: Any, customer: Customer) -> dict[str, str]:
    if customer.status != "active":
        return {}
    return {
        "subscription_url": app.state.settings.public_base_url
        + "/s/"
        + decrypt(app.state.settings, customer.token_encrypted, customer.token_hash)
    }


async def _activate(panel_args: dict[str, Any]) -> None:
    # The operation transport has a 15-second timeout. Return the sale ID and
    # pending status before that deadline when the upstream is slow.
    async with asyncio.timeout(10):
        await operator.panel_operation("sale-activate", panel_args)


def execute_sale(operation: str, args: dict[str, Any]) -> dict[str, Any]:
    app = operator.APPLICATION.get()
    if app is None:
        raise operator.OperatorError("Sales require the authenticated operations API")
    sessions = app.state.sessions
    if operation == "sale-list":
        with sessions() as db:
            rows = db.scalars(
                select(BillingAction)
                .where(BillingAction.operation.in_(("sale-new", "sale-record")))
                .order_by(BillingAction.created_at.desc(), BillingAction.key)
                .limit(25)
            )
            return {"sales": [_status(db, item) for item in rows]}
    if operation in {"sale-new", "sale-record"}:
        sale = SaleInput.model_validate({k: v for k, v in args.items() if k != "backend_id"})
        sale_id = str(sale.key)
        backend = operator.backend_id()
        details = {**sale.model_dump(mode="json", exclude_unset=True), "backend_id": backend}
        with sessions() as db:
            if db.get(BillingAction, sale_id) is None:
                if operation == "sale-record":
                    sale.customer = operator.resolve(sale.customer)["id"]
                if sale.referrer:
                    sale.referrer = operator.resolve(sale.referrer)["id"]
        with sessions() as db:
            billing.mutate(
                db,
                sale_id,
                operation,
                details,
                lambda: _record(db, sale, operation == "sale-new", backend),
            )
    else:
        sale_id = str(UUID(args["id"]))
    with sessions() as db:
        action = billing.require(db, BillingAction, sale_id)
        if action.operation not in {"sale-new", "sale-record"}:
            raise HTTPException(404, "Sale not found")
        result = _status(db, action)
        if operation == "sale-show" or result["status"] == "recorded":
            return result
        if result["status"] == "activated":
            return {
                **result,
                **_delivery(app, billing.require(db, Customer, result["customer_id"])),
            }
        purchase = billing.require(db, Purchase, result["purchase_id"])
        customer = billing.require(db, Customer, purchase.customer_id)
        if (
            purchase.cancelled_at
            or result["outstanding"] != "0"
            or result["payment_status"] != "confirmed"
            or customer.status != "disabled"
            or customer.mapping.upstream_username != action.details["customer"]
            or customer.mapping.backend_id != action.details["backend_id"]
        ):
            return {**result, "message": "Sale or customer changed. Review before activation."}
        panel_args = {
            "username": customer.mapping.upstream_username,
            "sale_id": sale_id,
            "quota_bytes": purchase.quota_bytes,
            "days": purchase.duration_days,
            "inbounds": action.details.get("inbounds", "default"),
        }
        backend = customer.mapping.backend_id
    token = operator.SELECTED.set(backend)
    try:
        asyncio.run(_activate(panel_args))
    except (
        TimeoutError,
        UpstreamError,
        PermissionError,
        operator.OperatorError,
        ValueError,
    ) as error:
        return {
            **result,
            "message": "Payment recorded. Activation pending. Use sale resume with the sale ID.",
            **(
                {"activation_detail": str(error)}
                if isinstance(error, operator.OperatorError)
                else {}
            ),
        }
    finally:
        operator.SELECTED.reset(token)
    with sessions() as db:
        begin_business_write(db)
        action = billing.require(db, BillingAction, sale_id)
        result = _status(db, action)
        customer = billing.require(db, Customer, result["customer_id"])
        if result["status"] == "activation_pending":
            if (
                result["outstanding"] != "0"
                or result["payment_status"] != "confirmed"
                or customer.status != "disabled"
                or (customer.mapping.backend_id, customer.mapping.upstream_username)
                != (backend, panel_args["username"])
            ):
                return {
                    **result,
                    "message": "Panel account created. Sale changed. Review before delivery.",
                }
            customer.status = "active"
            db.add(
                BillingAction(
                    key="fulfilled:" + sale_id,
                    operation="sale.fulfilled",
                    request_hash="",
                    details={},
                    result={},
                )
            )
            db.commit()
        return {**result, "status": "activated", **_delivery(app, customer)}
