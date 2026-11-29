"""Combine account-owned payment orders and credit-ledger history."""

from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import DateTime, Integer, String, and_, case, cast, exists, func, literal, or_, select, union_all
from sqlalchemy.orm import Session

from backend.api.payment_provider import EXPIRY_DAYS, utc
from backend.db.credits import TRIAL_CREDITS
from backend.db.models import CreditAction, CreditGrant, User
from backend.db.payment_models import PaymentOrder


def read_cursor(cursor: str | None) -> tuple[datetime, str] | None:
    if cursor is None:
        return None
    try:
        date, key = json.loads(base64.urlsafe_b64decode(cursor).decode())
        parsed = datetime.fromisoformat(date)
        if not isinstance(key, str) or not 1 <= len(key) <= 128 or parsed.tzinfo is None:
            raise ValueError
        return utc(parsed), key
    except (ValueError, TypeError, AttributeError, UnicodeError, binascii.Error):
        raise HTTPException(422, detail={"code": "invalid_billing_cursor"}) from None


def write_cursor(occurred_at: datetime, key: str) -> str:
    data = json.dumps([utc(occurred_at).isoformat(), key], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(data).decode()


def time_string(value: datetime | None) -> str | None:
    return utc(value).isoformat() if value is not None else None


def _history_query(user: User, now: datetime):
    # Keep every order as one row. Paid orders already represent their grant.
    no_money = literal(None, type_=Integer)
    no_text = literal(None, type_=String)
    no_date = literal(None, type_=DateTime(timezone=True))
    paid_order = PaymentOrder.status == "paid"
    order_rows = select(
        (literal("order:") + PaymentOrder.id).label("id"),
        literal("top_up").label("kind"),
        PaymentOrder.status.label("status"),
        func.coalesce(PaymentOrder.paid_at, PaymentOrder.updated_at).label("occurred_at"),
        case((paid_order, PaymentOrder.credits), else_=0).label("tokens_change"),
        PaymentOrder.amount_minor.label("amount_minor"),
        PaymentOrder.currency.label("currency"),
        PaymentOrder.reference.label("reference"),
        PaymentOrder.id.label("order_id"),
        CreditGrant.expires_at.label("expires_at"),
    ).outerjoin(CreditGrant, CreditGrant.id == PaymentOrder.grant_id).where(PaymentOrder.user_id == user.id)
    grant_ref = literal("TOK-") + cast(CreditGrant.id, String)
    grants = select(
        literal("grant:") + cast(CreditGrant.id, String),
        CreditGrant.kind, literal("completed"), CreditGrant.created_at,
        CreditGrant.amount, no_money, no_text, grant_ref, no_text, CreditGrant.expires_at,
    ).where(CreditGrant.user_id == user.id, ~exists().where(PaymentOrder.grant_id == CreditGrant.id))
    spends = select(
        literal("spend:") + CreditAction.idempotency_key,
        literal("spend"), literal("completed"), CreditAction.created_at,
        -CreditAction.charged, no_money, no_text,
        literal("USE-") + func.substr(CreditAction.idempotency_key, 1, 8),
        no_text, no_date,
    ).where(CreditAction.user_id == user.id, CreditAction.charged > 0)
    expiries = select(
        literal("expiry:") + cast(CreditGrant.id, String), literal("expiry"),
        literal("expired"), CreditGrant.expires_at, -CreditGrant.remaining,
        no_money, no_text, func.coalesce(PaymentOrder.reference, grant_ref), PaymentOrder.id, CreditGrant.expires_at,
    ).outerjoin(PaymentOrder, PaymentOrder.grant_id == CreditGrant.id).where(
        CreditGrant.user_id == user.id, CreditGrant.expires_at <= now, CreditGrant.remaining > 0,
    )
    sources = [order_rows, grants, spends, expiries]
    if user.email_verified_at is not None:
        # Trial eligibility precedes materialization on the first spend.
        # Retain the same history row across that storage transition.
        sources[1] = grants.where(CreditGrant.kind != "trial")
        trial_amount = select(CreditGrant.amount).where(
            CreditGrant.user_id == user.id, CreditGrant.kind == "trial",
        ).scalar_subquery()
        sources.append(select(
            literal("trial"), literal("trial"), literal("completed"),
            literal(utc(user.email_verified_at), type_=DateTime(timezone=True)),
            func.coalesce(trial_amount, TRIAL_CREDITS), no_money, no_text, literal("TRIAL"), no_text, no_date,
        ))
    return union_all(*sources).subquery()


def history_page(db: Session, user: User, now: datetime, cursor: str | None, limit: int) -> dict[str, Any]:
    history = _history_query(user, now)
    query = select(history)
    after = read_cursor(cursor)
    if after is not None:
        date, key = after
        query = query.where(or_(
            history.c.occurred_at < date,
            and_(history.c.occurred_at == date, history.c.id < key),
        ))
    rows = db.execute(query.order_by(history.c.occurred_at.desc(), history.c.id.desc()).limit(limit + 1)).mappings().all()
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_cursor = write_cursor(last["occurred_at"], last["id"])
    entries = [
        {**row, "occurred_at": time_string(row["occurred_at"]), "expires_at": time_string(row["expires_at"])}
        for row in rows[:limit]
    ]
    return {"entries": entries, "next_cursor": next_cursor}
