"""Persist test orders and settle token grants under the existing account lock."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.api.payment_provider import AMOUNT_MINOR, CREDITS, CURRENCY, EXPIRY_DAYS, Checkout, utc
from backend.db.credits import lock_account
from backend.db.models import CreditGrant, User
from backend.db.payment_models import PaymentEvent, PaymentOrder, PaymentOrderKey

# Limit retries of ambiguous remote creates to a short window with the same provider key.
CHECKOUT_CREATE_RETRY_WINDOW = timedelta(minutes=15)
PAYMENT_CLOCK_SKEW = timedelta(minutes=5)


class OrderNotFound(Exception):
    pass


class SettlementConflict(Exception):
    pass


def own_order(db: Session, user_id: int, mode: str, order_id: str) -> PaymentOrder:
    order = db.get(PaymentOrder, order_id)
    if order is None or order.user_id != user_id or order.mode != mode:
        raise OrderNotFound
    return order


def create_order(db: Session, user_id: int, mode: str, key: str, now: datetime) -> PaymentOrder:
    lock_account(db, user_id)
    alias = db.get(PaymentOrderKey, (user_id, mode, key))
    order: PaymentOrder | None
    if alias is not None:
        order = own_order(db, user_id, mode, alias.order_id)
    else:
        order = db.scalar(select(PaymentOrder).where(
            PaymentOrder.user_id == user_id, PaymentOrder.mode == mode, PaymentOrder.status == "pending",
        ).order_by(PaymentOrder.created_at.desc()).limit(1))
        if order is None:
            order_uuid = uuid4()
            order = PaymentOrder(
                id=str(order_uuid), user_id=user_id, mode=mode, reference=order_uuid.hex,
                status="pending", amount_minor=AMOUNT_MINOR, currency=CURRENCY, credits=CREDITS,
                created_at=now, updated_at=now,
            )
            db.add(order)
            db.flush()
        db.add(PaymentOrderKey(user_id=user_id, mode=mode, idempotency_key=key, order_id=order.id))
    db.commit()
    return order


def _event_fingerprint(checkout: Checkout) -> str:
    payment = checkout.payment
    fields = [checkout.id, checkout.reference, checkout.status, payment.id if payment else None,
              payment.amount_minor if payment else None, payment.currency if payment else None,
              utc(payment.paid_at).isoformat() if payment else None]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def _confirm_paid(db: Session, order: PaymentOrder, checkout: Checkout, now: datetime) -> None:
    payment = checkout.payment
    if payment is None:
        raise SettlementConflict
    paid_at = utc(payment.paid_at)
    if (payment.amount_minor != order.amount_minor or payment.currency != order.currency
            or paid_at < utc(order.created_at).replace(microsecond=0)
            or paid_at > now + PAYMENT_CLOCK_SKEW):
        raise SettlementConflict
    if order.status == "paid":
        if (order.provider_payment_id != payment.id or order.paid_at is None
                or (order.mode != "simulator" and utc(order.paid_at) != paid_at)):
            raise SettlementConflict
        return
    if order.status != "pending":
        raise SettlementConflict
    other_order_id = db.scalar(select(PaymentOrder.id).where(
        PaymentOrder.mode == order.mode, PaymentOrder.provider_payment_id == payment.id,
    ))
    if other_order_id is not None:
        raise SettlementConflict
    grant = CreditGrant(
        user_id=order.user_id, kind="top_up", amount=order.credits, remaining=order.credits,
        expires_at=paid_at + timedelta(days=EXPIRY_DAYS), created_at=paid_at,
    )
    db.add(grant)
    db.flush()
    order.grant_id = grant.id
    order.provider_payment_id = payment.id
    order.status = "paid"
    order.paid_at = paid_at
    order.updated_at = now
    order.checkout_url = None


def settle_checkout(
    db: Session, mode: str, checkout: Checkout, now: datetime, *, event_id: str | None = None,
) -> PaymentOrder:
    """Persist provider evidence, paid order and one grant in one transaction."""
    user_id = db.scalar(select(PaymentOrder.user_id).where(
        PaymentOrder.mode == mode, PaymentOrder.reference == checkout.reference,
    ))
    if user_id is None:
        raise OrderNotFound
    # Keep the lock acquisition separate from the lookup's read transaction.
    db.rollback()
    lock_account(db, user_id)
    order = db.scalar(select(PaymentOrder).where(
        PaymentOrder.user_id == user_id, PaymentOrder.mode == mode, PaymentOrder.reference == checkout.reference,
    ))
    if order is None:
        raise OrderNotFound
    if order.provider_session_id is not None and order.provider_session_id != checkout.id:
        raise SettlementConflict
    if event_id is not None:
        fingerprint = _event_fingerprint(checkout)
        event = db.get(PaymentEvent, (mode, event_id))
        if event is not None:
            if event.order_id != order.id or event.fingerprint != fingerprint:
                raise SettlementConflict
            db.rollback()
            return order
        db.add(PaymentEvent(mode=mode, event_id=event_id, order_id=order.id,
                            fingerprint=fingerprint, recorded_at=now))

    order.provider_session_id = checkout.id
    if checkout.status == "paid":
        _confirm_paid(db, order, checkout, now)
    elif order.status == "pending":
        order.status = checkout.status
        if checkout.status != "pending":
            order.updated_at = now
            order.checkout_url = None
        elif checkout.url:
            order.checkout_url = checkout.url
    db.commit()
    return order


def ensure_verified(user: User) -> bool:
    return user.active and user.email_verified_at is not None


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
