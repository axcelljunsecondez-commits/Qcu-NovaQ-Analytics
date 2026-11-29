"""Local credit buckets and transaction-bound idempotency."""

from __future__ import annotations

import zlib
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from backend.db.models import CreditAction, CreditGrant, User

PRICES = {"generate_plans": 4, "run_current": 4, "run_suggested": 4, "run_checks": 8}
TRIAL_CREDITS = 20
TEST_GRANTS = {"top_up": 50, "monthly": 250}
GRANT_INTERVAL = timedelta(days=30)


class CreditBusy(Exception):
    """An overlapping transaction owns the credit lock."""


class InsufficientCredits(Exception):
    def __init__(self, required: int, available: int) -> None:
        self.required = required
        self.available = available


class CreditSession(Session):
    """Flush existing paid-handler commit points until the response can settle.

    The route commits once, with the saved result and debit in the same
    transaction. Disabled routes and all other requests use the ordinary Session.
    """

    defer_commit = False

    def commit(self) -> None:
        if self.defer_commit:
            self.flush()
        else:
            super().commit()


def lock_account(db: Session, user_id: int) -> None:
    """Serialize credit writes per account in Postgres, per writer in SQLite."""
    dialect = db.get_bind().dialect.name
    try:
        if dialect == "postgresql":
            db.execute(
                select(User.id).where(User.id == user_id).with_for_update(nowait=True, key_share=True)
            ).scalar_one()
        else:
            db.execute(update(User).where(User.id == user_id).values(id=User.id))
    except OperationalError as exc:
        driver_error = exc.orig
        if (getattr(driver_error, "sqlstate", None) == "55P03"
                or str(driver_error) in {"database is locked", "database table is locked"}):
            raise CreditBusy from exc
        raise


def _active_grants(db: Session, user_id: int, now: datetime) -> list[CreditGrant]:
    return list(db.scalars(
        select(CreditGrant)
        .where(CreditGrant.user_id == user_id, (CreditGrant.expires_at > now) | CreditGrant.expires_at.is_(None))
        .order_by(CreditGrant.expires_at.is_(None), CreditGrant.expires_at, CreditGrant.id)
    ))


def _expiration_text(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def credit_snapshot(db: Session, user: User, now: datetime) -> dict[str, Any]:
    grants = _active_grants(db, user.id, now)
    rows = [
        {"id": grant.id, "kind": grant.kind, "remaining": grant.remaining, "expires_at": _expiration_text(grant.expires_at)}
        for grant in grants
    ]
    available = sum(grant.remaining for grant in grants)
    if user.email_verified_at is not None and not any(grant.kind == "trial" for grant in grants):
        available += TRIAL_CREDITS
        rows.append({"id": None, "kind": "trial", "remaining": TRIAL_CREDITS, "expires_at": None})
    return {"enabled": True, "available_credits": available, "prices": PRICES, "grants": rows}


def ensure_trial(db: Session, user: User, now: datetime) -> None:
    if user.email_verified_at is None:
        return
    exists = db.scalar(select(CreditGrant.id).where(CreditGrant.user_id == user.id, CreditGrant.kind == "trial"))
    if exists is None:
        db.add(CreditGrant(user_id=user.id, kind="trial", amount=TRIAL_CREDITS, remaining=TRIAL_CREDITS, created_at=now))
        db.flush()


def reserve_credits(db: Session, user: User, now: datetime, price: int) -> list[dict[str, int]]:
    """Within the account lock, deduct live credits and keep the allocation as evidence."""
    ensure_trial(db, user, now)
    grants = _active_grants(db, user.id, now)
    available = sum(grant.remaining for grant in grants)
    if available < price:
        raise InsufficientCredits(price, available)
    allocation: list[dict[str, int]] = []
    outstanding = price
    for grant in grants:
        spent = min(outstanding, grant.remaining)
        if spent:
            grant.remaining -= spent
            allocation.append({"grant_id": grant.id, "credits": spent})
            outstanding -= spent
            if not outstanding:
                break
    return allocation


def has_active_monthly(db: Session, user_id: int, now: datetime) -> bool:
    return db.scalar(select(CreditGrant.id).where(
        CreditGrant.user_id == user_id, CreditGrant.kind == "monthly", CreditGrant.expires_at > now,
    ).limit(1)) is not None


def record_capture(
    db: Session,
    user_id: int,
    key: str,
    fingerprint: str,
    action: str,
    allocation: list[dict[str, int]],
    status_code: int,
    response_body: bytes,
    now: datetime,
) -> None:
    db.add(CreditAction(
        user_id=user_id,
        idempotency_key=key,
        fingerprint=fingerprint,
        action=action,
        charged=sum(part["credits"] for part in allocation),
        allocation=allocation,
        status_code=status_code,
        response_zlib=zlib.compress(response_body),
        created_at=now,
    ))


def replay_body(action: CreditAction) -> bytes:
    return zlib.decompress(action.response_zlib)
