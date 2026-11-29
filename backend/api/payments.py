"""Authenticated test checkout, read-only history and PayMongo callback."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from backend.api.credit_gate import require_idempotency_key
from backend.api.deps import get_current_user, user_rate_limit
from backend.api.payment_history import history_page, read_cursor, time_string, write_cursor
from backend.api.payment_provider import (
    AMOUNT_MINOR,
    CREDITS,
    CURRENCY,
    EXPIRY_DAYS,
    Checkout,
    InvalidProviderData,
    InvalidSignature,
    PaymentStatus,
    PayMongoTest,
    ProviderUnavailable,
    SimulatedProvider,
    utc,
)
from backend.db.credits import CreditBusy
from backend.db.models import CreditGrant, User
from backend.db.payment_models import PaymentOrder
from backend.db.payment_orders import (
    CHECKOUT_CREATE_RETRY_WINDOW,
    OrderNotFound,
    SettlementConflict,
    create_order,
    ensure_verified,
    now_utc,
    own_order,
    settle_checkout,
)
from backend.db.session import get_db

WEBHOOK_MAX_BYTES = 256 * 1024
PACKAGE = {"amount_minor": AMOUNT_MINOR, "currency": CURRENCY, "credits": CREDITS, "expiry_days": EXPIRY_DAYS}


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/billing", tags=["test-payments"], dependencies=[Depends(_private)])
Provider = PayMongoTest | SimulatedProvider
Limit = Annotated[int, Query(ge=1, le=50)]
Cursor = Annotated[str | None, Query(max_length=512)]


class NewOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SimulateOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: PaymentStatus


def _mode(request: Request) -> str:
    mode = request.app.state.settings.gcash_mode
    if mode not in {"simulator", "paymongo_test"}:
        raise HTTPException(404, detail={"code": "payments_disabled"})
    return str(mode)


def _provider(request: Request) -> Provider:
    provider: Provider = request.app.state.payment_provider
    return provider


def _order_out(db: Session, order: PaymentOrder, *, direct: bool = False) -> dict[str, Any]:
    grant = db.get(CreditGrant, order.grant_id) if order.grant_id is not None else None
    return {
        "id": order.id, "mode": order.mode, "status": order.status, "reference": order.reference,
        "amount_minor": order.amount_minor, "currency": order.currency, "credits": order.credits,
        "created_at": time_string(order.created_at), "updated_at": time_string(order.updated_at),
        "paid_at": time_string(order.paid_at), "expires_at": time_string(grant.expires_at if grant else None),
        "checkout_url": order.checkout_url if direct and order.status == "pending" else None,
    }


def _own(db: Session, user: User, mode: str, order_id: str) -> PaymentOrder:
    try:
        return own_order(db, user.id, mode, order_id)
    except OrderNotFound:
        raise HTTPException(404, detail={"code": "payment_order_not_found"}) from None


def _checkout_error(exc: Exception, order_id: str | None = None) -> HTTPException:
    detail: dict[str, Any] = {}
    if order_id is not None:
        detail["order_id"] = order_id
    if isinstance(exc, CreditBusy):
        return HTTPException(409, detail={"code": "credit_request_in_progress", **detail})
    if isinstance(exc, OrderNotFound):
        return HTTPException(404, detail={"code": "payment_order_not_found", **detail})
    if isinstance(exc, (InvalidProviderData, SettlementConflict, IntegrityError)):
        return HTTPException(409, detail={"code": "payment_confirmation_mismatch", **detail})
    return HTTPException(503, detail={"code": "payment_provider_unavailable", **detail})


def _initialize(
    db: Session, provider: Provider, order: PaymentOrder, *, reconcile: bool = False,
) -> PaymentOrder:
    if order.status != "pending":
        return order
    if order.provider_session_id is not None and not (reconcile and isinstance(provider, PayMongoTest)):
        return order
    now = now_utc()
    order_id, session_id, reference, mode = order.id, order.provider_session_id, order.reference, order.mode
    if session_id is None and now - utc(order.created_at) > CHECKOUT_CREATE_RETRY_WINDOW:
        # A timed-out create with unknown remote status must not produce a fresh remote session.
        return order
    db.rollback()
    try:
        if session_id is None:
            checkout = provider.create(reference, order_id)
        elif isinstance(provider, PayMongoTest):
            checkout = provider.retrieve(session_id)
        else:
            raise InvalidProviderData("An unavailable reconciliation path")
        if checkout.reference != reference:
            raise InvalidProviderData("Checkout reference differs from the order")
        return settle_checkout(db, mode, checkout, now_utc())
    except (CreditBusy, IntegrityError, InvalidProviderData, OrderNotFound, ProviderUnavailable, SettlementConflict) as exc:
        raise _checkout_error(exc, order_id) from None


@router.get("/orders")
def list_orders(
    request: Request, limit: Limit = 30, cursor: Cursor = None,
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> dict[str, Any]:
    mode = _mode(request)
    statement = select(PaymentOrder).where(PaymentOrder.user_id == user.id, PaymentOrder.mode == mode)
    after = read_cursor(cursor)
    if after is not None:
        date, key = after
        statement = statement.where(or_(
            PaymentOrder.created_at < date, and_(PaymentOrder.created_at == date, PaymentOrder.id < key),
        ))
    rows = db.scalars(statement.order_by(PaymentOrder.created_at.desc(), PaymentOrder.id.desc()).limit(limit + 1)).all()
    next_cursor = write_cursor(rows[limit - 1].created_at, rows[limit - 1].id) if len(rows) > limit else None
    return {
        "orders": [_order_out(db, order) for order in rows[:limit]],
        "next_cursor": next_cursor, "mode": mode, "package": PACKAGE,
    }


@router.get("/history")
def get_history(
    request: Request, limit: Limit = 30, cursor: Cursor = None,
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> dict[str, Any]:
    _mode(request)
    return history_page(db, user, now_utc(), cursor, limit)


@router.post("/orders", dependencies=[Depends(user_rate_limit("compute"))])
def start_order(
    request: Request, payload: NewOrder | None = None,
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> dict[str, Any]:
    mode = _mode(request)
    if not ensure_verified(user):
        raise HTTPException(403, detail={"code": "verified_email_required"})
    key = require_idempotency_key(request)
    try:
        order = create_order(db, user.id, mode, key, now_utc())
    except CreditBusy as exc:
        raise _checkout_error(exc) from None
    return _order_out(db, _initialize(db, _provider(request), order), direct=True)


@router.get("/orders/{order_id}")
def get_order(
    order_id: str, request: Request,
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> dict[str, Any]:
    return _order_out(db, _own(db, user, _mode(request), order_id), direct=True)


@router.post("/orders/{order_id}/reconcile", dependencies=[Depends(user_rate_limit("compute"))])
def reconcile_order(
    order_id: str, request: Request,
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> dict[str, Any]:
    order = _own(db, user, _mode(request), order_id)
    return _order_out(db, _initialize(db, _provider(request), order, reconcile=True), direct=True)


@router.post("/orders/{order_id}/simulate", dependencies=[Depends(user_rate_limit("compute"))])
def simulate_payment(
    order_id: str, payload: SimulateOutcome, request: Request,
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> dict[str, Any]:
    if _mode(request) != "simulator" or not isinstance(provider := _provider(request), SimulatedProvider):
        raise HTTPException(404, detail={"code": "payment_simulator_disabled"})
    order = _own(db, user, "simulator", order_id)
    if order.status != "pending" or payload.outcome == "pending":
        return _order_out(db, order, direct=True)
    now = now_utc()
    checkout = provider.outcome(order.provider_session_id or "sim_" + order.id, order.reference, payload.outcome, now)
    try:
        settled = settle_checkout(db, "simulator", checkout, now)
    except (CreditBusy, IntegrityError, OrderNotFound, SettlementConflict) as exc:
        raise _checkout_error(exc, order_id) from None
    return _order_out(db, settled, direct=True)


@router.post("/webhooks/paymongo")
async def paymongo_callback(request: Request, db: Session = Depends(get_db)) -> Response:
    if _mode(request) != "paymongo_test" or not isinstance(provider := _provider(request), PayMongoTest):
        raise HTTPException(404, detail={"code": "paymongo_test_disabled"})
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > WEBHOOK_MAX_BYTES:
            raise HTTPException(413, detail={"code": "payment_event_too_large"})
        raw.extend(chunk)

    def accepts_reference(reference: str) -> bool:
        return db.scalar(select(PaymentOrder.id).where(
            PaymentOrder.mode == "paymongo_test", PaymentOrder.reference == reference,
        )) is not None

    try:
        event: tuple[str, Checkout] | None = await run_in_threadpool(
            provider.webhook, bytes(raw), request.headers.get("Paymongo-Signature", ""),
            accepts_reference,
        )
        if event is not None:
            event_id, checkout = event
            await run_in_threadpool(settle_checkout, db, "paymongo_test", checkout, now_utc(), event_id=event_id)
    except InvalidSignature:
        raise HTTPException(403, detail={"code": "invalid_payment_signature"}) from None
    except OrderNotFound:
        await run_in_threadpool(db.rollback)
    except (CreditBusy, IntegrityError, InvalidProviderData, ProviderUnavailable, SettlementConflict) as exc:
        raise _checkout_error(exc) from None
    return JSONResponse({"received": True}, headers={"Cache-Control": "private, no-store"})
