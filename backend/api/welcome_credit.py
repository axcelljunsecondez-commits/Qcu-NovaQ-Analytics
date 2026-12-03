"""Optional signup credits without exposing an IP address to the billing API."""

from __future__ import annotations

import hmac
import ipaddress
from datetime import datetime, timedelta, timezone

from fastapi import Request
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.api.billing import _eligible_for_welcome_credit, _record_welcome_credit, _welcome_credit
from backend.api.settings import Settings
from backend.db.billing_models import WelcomeCreditDecision
from backend.db.models import User

AUTO_GRANTS_PER_IP = 3
AUTO_GRANT_WINDOW = timedelta(hours=24)


def _ip_key(request: Request) -> bytes | None:
    settings: Settings = request.app.state.settings
    if settings.proxy_mode == "pages_signed":
        host = getattr(request.state, "verified_client_ip", None)
    elif settings.environment in {"development", "test"} and request.client is not None:
        host = request.client.host
    else:
        host = None
    if not isinstance(host, str) or "%" in host or settings.welcome_ip_hmac_key is None:
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return hmac.digest(settings.welcome_ip_hmac_key, address.packed, "sha256")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _lock_account(db: Session, account_id: int) -> User | None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET LOCAL lock_timeout = '1500ms'"))
    # The update also acquires SQLite's database writer lock before quota reads.
    locked = db.scalar(
        update(User)
        .where(User.id == account_id, User.welcome_credit_unsettled.is_(True))
        .values(id=User.id)
        .returning(User.id)
    )
    return db.get(User, locked, populate_existing=True) if locked is not None else None


def _settle(db: Session, account_id: int, digest: bytes | None) -> None:
    user = _lock_account(db, account_id)
    if user is None or not _eligible_for_welcome_credit(user):
        return
    decision = db.get(WelcomeCreditDecision, account_id, populate_existing=True)
    if decision is None:
        decision = WelcomeCreditDecision(account_id=account_id, status="awaiting_verification")
        db.add(decision)
    if decision.status == "awaiting_verification":
        _decide(db, decision, digest)
    user.welcome_credit_unsettled = False


def _decide(db: Session, decision: WelcomeCreditDecision, digest: bytes | None) -> None:
    account_id = decision.account_id
    if _welcome_credit(db, account_id) is not None:
        decision.status = "manual_granted"
        decision.decided_at = _now()
        return
    if digest is None:
        decision.status = "pending"
        decision.decided_at = _now()
        return
    if db.get_bind().dialect.name == "postgresql":
        lock_key = int.from_bytes(digest[:8], "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
    now = _now()
    cutoff = now - AUTO_GRANT_WINDOW
    ip_key = digest.hex()
    # Clear obsolete network keys when the same network is checked again.
    db.execute(update(WelcomeCreditDecision).where(
        WelcomeCreditDecision.ip_key == ip_key, WelcomeCreditDecision.decided_at <= cutoff,
    ).values(ip_key=None))
    used = db.scalar(select(func.count()).select_from(WelcomeCreditDecision).where(
        WelcomeCreditDecision.status == "auto_granted",
        WelcomeCreditDecision.ip_key == ip_key,
        WelcomeCreditDecision.decided_at > cutoff,
    ))
    decision.decided_at = now
    if used is not None and used < AUTO_GRANTS_PER_IP:
        decision.status = "auto_granted"
        decision.ip_key = ip_key
        _record_welcome_credit(db, account_id, account_id, now)
    else:
        decision.status = "pending"


def settle_verified_signup(db: Session, request: Request, user: User, *, allow_auto_issue: bool = False) -> None:
    """Settle once; the caller owns the surrounding successful auth transaction."""
    if not request.app.state.settings.auto_welcome_credit_enabled or not user.welcome_credit_unsettled:
        return
    if not _eligible_for_welcome_credit(user):
        return
    # Flush auth writes before entering the savepoint reserved for the credit.
    db.flush()
    account_id = user.id
    digest = _ip_key(request) if allow_auto_issue else None
    # A later login can recover a hold but cannot use a replacement IP to grant credit.
    attempts = (digest, None) if digest is not None else (None,)
    for attempt in attempts:
        try:
            with db.begin_nested():
                _settle(db, account_id, attempt)
            return
        except SQLAlchemyError:
            request.app.state.logger.warning("event=welcome_credit_decision_unavailable")
