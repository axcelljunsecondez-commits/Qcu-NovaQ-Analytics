"""Owner-issued token grants and local-only simulated billing."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, aliased
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.api.deps import get_current_user, require_role
from backend.db.billing_models import (
    WELCOME_CREDIT_CAMPAIGN,
    WELCOME_CREDIT_TOKENS,
    BillingEntry,
    BillingGrant,
    BillingRequest,
    WelcomeCreditDecision,
)
from backend.db.models import User
from backend.db.session import get_db

router = APIRouter(prefix="/billing", tags=["local-billing"])
owner_grants_router = APIRouter(prefix="/billing", tags=["owner-token-grants"])
PROVIDER = "mock"
PROVIDER_ENVIRONMENT = "local"
MANUAL_GRANT_PREFIX = "ManualGrant:"
CONFIRMATION_SECONDS = 300
GIFT_DEFAULTS = {"tokens": 40, "expiry_days": 30}
ACTION_PRICES = {"generate_plans": 4, "run_current": 4, "run_suggested": 4, "run_checks": 8}


class BillingPrivacyMiddleware:
    """Keep account snapshots and owner responses out of shared and browser caches."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "").rstrip("/")
        if path != "/billing/me" and path != "/billing/admin" and not path.startswith("/billing/admin/"):
            await self.app(scope, receive, send)
            return

        async def private_response(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "private, no-store"
            await send(message)

        await self.app(scope, receive, private_response)


@dataclass(frozen=True)
class Pack:
    id: str
    name: str
    price_centavos: int
    tokens: int
    expiry_days: int = 30


PACKS = {pack.id: pack for pack in (
    Pack("starter", "Starter", 4900, 50),
    Pack("standard", "Standard", 9900, 120),
    Pack("plus", "Plus", 19900, 260),
)}

AccountId = Annotated[int, Field(strict=True, gt=0)]


class BillingInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class TopUp(BillingInput):
    kind: Literal["top_up"]
    account_id: AccountId
    pack_id: Literal["starter", "standard", "plus"]
    payment_reference: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{2,95}$")
    amount_centavos: int = Field(strict=True, gt=0)
    paid_at: AwareDatetime

    @field_validator("payment_reference")
    @classmethod
    def canonical_reference(cls, value: str) -> str:
        return value.upper()

    @field_validator("paid_at")
    @classmethod
    def canonical_time(cls, value: datetime) -> datetime:
        return value.astimezone(timezone.utc)


class Gift(BillingInput):
    kind: Literal["gift"]
    account_id: AccountId
    campaign: str = Field(min_length=1, max_length=100)
    tokens: int = Field(strict=True, gt=0, le=100_000)
    expiry_days: int = Field(strict=True, gt=0, le=365)

    @field_validator("campaign")
    @classmethod
    def canonical_campaign(cls, value: str) -> str:
        normalized = " ".join(value.split()).lower()
        if len(normalized) > 100:
            raise ValueError("Normalized campaign name exceeds 100 characters")
        return normalized


class Reverse(BillingInput):
    kind: Literal["reverse"]
    entry_id: AccountId
    reason: str = Field(min_length=1, max_length=500)


class Reassign(BillingInput):
    kind: Literal["reassign"]
    entry_id: AccountId
    account_id: AccountId
    reason: str = Field(min_length=1, max_length=500)


Action = Annotated[TopUp | Gift | Reverse | Reassign, Field(discriminator="kind")]


class Commit(BillingInput):
    action: Action
    request_id: UUID
    confirmation_token: str = Field(pattern=r"^\d{1,12}\.[0-9a-f]{64}$")
    acknowledge_repeat: bool = Field(default=False, strict=True)


class ManualGrant(BillingInput):
    account_id: AccountId
    tokens: int = Field(strict=True, gt=0, le=100_000)
    expiry_days: int = Field(strict=True, gt=0, le=365)
    request_id: UUID


def _error(status: int, code: str, **details: Any) -> NoReturn:
    raise HTTPException(status, detail={"code": code, **details})


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(timezone.utc)


def _account(user: User) -> dict[str, Any]:
    return {"id": user.id, "email": user.email}


def _owner(user: User = Depends(require_role("admin"))) -> User:
    if user.email_verified_at is None:
        _error(403, "verified_owner_required")
    return user


def _user(db: Session, account_id: int) -> User:
    user = db.get(User, account_id, populate_existing=True)
    if user is None:
        _error(404, "account_not_found")
    return user


def _require_current_owner(db: Session, account_id: int) -> None:
    actor = _user(db, account_id)
    if actor.role != "admin" or not actor.active or actor.email_verified_at is None:
        _error(403, "verified_owner_required")


def _recipient(db: Session, account_id: int) -> User:
    user = _user(db, account_id)
    if not user.active or user.email_verified_at is None:
        _error(409, "recipient_ineligible")
    return user


def _lock_accounts(db: Session, *account_ids: int) -> None:
    """Acquire write locks in account-ID order, including SQLite's writer lock."""
    for account_id in sorted(set(account_ids)):
        locked = db.scalar(update(User).where(User.id == account_id).values(id=User.id).returning(User.id))
        if locked is None:
            _error(404, "account_not_found")


def _child(db: Session, entry_id: int) -> str | None:
    return db.scalar(select(BillingEntry.kind).where(BillingEntry.related_entry_id == entry_id))


def _owner_grant_filter():
    # Simulated gift names are always lowercase. SUBSTR equality is case-sensitive
    # on both ledger databases, unlike SQLite's default LIKE operator.
    return or_(
        BillingEntry.campaign == WELCOME_CREDIT_CAMPAIGN,
        func.substr(BillingEntry.campaign, 1, len(MANUAL_GRANT_PREFIX)) == MANUAL_GRANT_PREFIX,
    )


def _welcome_credit(db: Session, account_id: int) -> BillingEntry | None:
    return db.scalar(select(BillingEntry).where(
        BillingEntry.account_id == account_id, BillingEntry.campaign == WELCOME_CREDIT_CAMPAIGN,
    ))


def _eligible_for_welcome_credit(user: User) -> bool:
    return user.active and user.role == "analyst" and user.email_verified_at is not None


def _balance(db: Session, account_id: int, now: datetime, *, manual_only: bool = False) -> int:
    correction = aliased(BillingEntry)
    query = (
        select(func.coalesce(func.sum(BillingGrant.remaining), 0))
        .join(BillingEntry, BillingEntry.id == BillingGrant.entry_id)
        .outerjoin(correction, correction.related_entry_id == BillingEntry.id)
        .where(BillingEntry.account_id == account_id, correction.id.is_(None))
    )
    if manual_only:
        query = query.where(_owner_grant_filter(), or_(BillingEntry.expires_at > now, BillingEntry.expires_at.is_(None)))
    else:
        query = query.where(BillingEntry.expires_at > now)
    return int(db.execute(query).scalar_one())


def _entry_view(
    entry: BillingEntry, grant: BillingGrant | None, child_kind: str | None, now: datetime, *, owner: bool,
) -> dict[str, Any]:
    status = "recorded"
    if grant is not None:
        if child_kind == "reversal":
            status = "reversed"
        elif child_kind == "reassigned_out":
            status = "reassigned"
        elif entry.expires_at is not None and _utc(entry.expires_at) <= now:
            status = "expired"
        else:
            status = "active" if grant.remaining else "used"
    view: dict[str, Any] = {
        "id": entry.id, "kind": "credit" if entry.kind == "gift" and not owner else entry.kind,
        "tokens": entry.tokens, "status": status,
        "created_at": _utc(entry.created_at).isoformat(),
        "expires_at": _utc(entry.expires_at).isoformat() if entry.expires_at is not None else None,
    }
    if entry.campaign == WELCOME_CREDIT_CAMPAIGN:
        view["kind"] = "welcome_credit"
        if owner:
            view["actor_id"] = entry.actor_id
        return view
    if entry.campaign and entry.campaign.startswith(MANUAL_GRANT_PREFIX):
        if owner:
            view.update(kind="manual_grant", actor_id=entry.actor_id)
        return view
    view.update(pack_id=entry.pack_id, action=entry.action)
    if owner:
        view.update(
            campaign=entry.campaign,
            related_entry_id=entry.related_entry_id, payment_reference=entry.payment_reference,
            amount_centavos=entry.amount_centavos, reason=entry.reason, actor_id=entry.actor_id,
            provider=entry.provider, provider_environment=entry.provider_environment,
            paid_at=_utc(entry.paid_at).isoformat() if entry.paid_at else None,
        )
    return view


def _history(db: Session, account_id: int, now: datetime, *, owner: bool, manual_only: bool) -> list[dict[str, Any]]:
    correction = aliased(BillingEntry)
    query = (
        select(BillingEntry, BillingGrant, correction.kind)
        .outerjoin(BillingGrant, BillingGrant.entry_id == BillingEntry.id)
        .outerjoin(correction, correction.related_entry_id == BillingEntry.id)
        .where(BillingEntry.account_id == account_id)
        .order_by(BillingEntry.id.desc())
    )
    if manual_only:
        query = query.where(_owner_grant_filter())
    else:
        query = query.where(BillingEntry.expires_at.is_not(None))
    rows = db.execute(query)
    return [_entry_view(entry, grant, child_kind, now, owner=owner) for entry, grant, child_kind in rows]


def _snapshot(
    db: Session, user: User, *, owner: bool, manual_only: bool = False, auto_welcome: bool = False,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    result = {
        "balance": _balance(db, user.id, now, manual_only=manual_only),
        "history": _history(db, user.id, now, owner=owner, manual_only=manual_only),
    }
    if owner:
        result["account"] = _account(user)
        if manual_only:
            result["welcome_credit_issued"] = _welcome_credit(db, user.id) is not None
            result["welcome_credit_eligible"] = _eligible_for_welcome_credit(user)
        else:
            result["gift_defaults"] = GIFT_DEFAULTS
    if auto_welcome:
        decision = db.get(WelcomeCreditDecision, user.id)
        result["welcome_credit_pending"] = decision is not None and decision.status == "pending"
    return result


@router.get("/catalog")
def catalog() -> dict[str, Any]:
    return {
        "packs": [asdict(pack) for pack in PACKS.values()],
        "action_prices": ACTION_PRICES,
    }


@router.get("/me")
@owner_grants_router.get("/me")
def own_history(request: Request, db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> dict[str, Any]:
    settings = request.app.state.settings
    return _snapshot(db, user, owner=False, manual_only=settings.owner_token_grants_enabled,
                     auto_welcome=settings.auto_welcome_credit_enabled)


@router.get("/admin/accounts/{account_id}")
@owner_grants_router.get("/admin/accounts/{account_id}")
def admin_history(
    account_id: int, request: Request, db: Session = Depends(get_db), _actor: User = Depends(_owner),
) -> dict[str, Any]:
    settings = request.app.state.settings
    return _snapshot(db, _user(db, account_id), owner=True, manual_only=settings.owner_token_grants_enabled,
                     auto_welcome=settings.auto_welcome_credit_enabled)


@dataclass
class Prepared:
    recipient: User
    tokens: int
    expiry: datetime
    details: dict[str, Any]
    source: BillingEntry | None = None

    def view(self, db: Session, now: datetime) -> dict[str, Any]:
        return {
            "recipient": _account(self.recipient), "balance": _balance(db, self.recipient.id, now),
            "tokens": self.tokens, "expires_at": self.expiry.isoformat(), "warning": None, **self.details,
        }


def _payment(db: Session, action: TopUp, now: datetime) -> Prepared:
    existing = db.scalar(select(BillingEntry).where(
        BillingEntry.provider == PROVIDER, BillingEntry.provider_environment == PROVIDER_ENVIRONMENT,
        BillingEntry.payment_reference == action.payment_reference,
    ))
    if existing is not None:
        _error(
            409, "payment_reference_used", account=_account(_user(db, existing.account_id)),
            entry=_entry_view(existing, db.get(BillingGrant, existing.id), _child(db, existing.id), now, owner=True),
        )
    recipient = _recipient(db, action.account_id)
    pack = PACKS[action.pack_id]
    if action.amount_centavos != pack.price_centavos:
        _error(422, "pack_price_mismatch", expected_amount_centavos=pack.price_centavos)
    if action.paid_at > now or action.paid_at <= now - timedelta(days=pack.expiry_days):
        _error(422, "invalid_payment_date")
    expiry = action.paid_at + timedelta(days=pack.expiry_days)
    recent = db.scalars(select(BillingEntry).where(
        BillingEntry.kind.in_(("top_up", "reassigned_in")),
        BillingEntry.account_id == recipient.id, BillingEntry.pack_id == pack.id,
        BillingEntry.created_at > now - timedelta(hours=24),
    ).order_by(BillingEntry.id.desc()))
    entries = [
        _entry_view(row, db.get(BillingGrant, row.id), _child(db, row.id), now, owner=True) for row in recent
    ]
    return Prepared(recipient, pack.tokens, expiry, {
        "pack_id": pack.id, "payment_reference": action.payment_reference,
        "amount_centavos": action.amount_centavos, "paid_at": action.paid_at.isoformat(),
        "warning": {"code": "similar_top_up", "entries": entries} if entries else None,
    })


def _payment_entry(db: Session, entry_id: int) -> BillingEntry:
    entry = db.get(BillingEntry, entry_id, populate_existing=True)
    if entry is None or entry.kind not in {"top_up", "reassigned_in"}:
        _error(404, "top_up_not_found")
    return entry


def _prepare(db: Session, action: Action, now: datetime, issued_at: datetime) -> Prepared:
    if isinstance(action, TopUp):
        return _payment(db, action, now)
    if isinstance(action, Gift):
        recipient = _recipient(db, action.account_id)
        prior = db.scalar(select(BillingEntry.id).where(
            BillingEntry.account_id == recipient.id, BillingEntry.campaign == action.campaign,
        ))
        if prior is not None:
            _error(409, "gift_already_claimed")
        return Prepared(recipient, action.tokens, issued_at + timedelta(days=action.expiry_days), {
            "campaign": action.campaign,
        })
    entry = _payment_entry(db, action.entry_id)
    grant = db.get(BillingGrant, entry.id, populate_existing=True)
    if grant is None or _child(db, entry.id) is not None:
        _error(409, "grant_already_corrected")
    source = _user(db, entry.account_id)
    if entry.expires_at is None:
        _error(409, "grant_expiry_unavailable")
    expiry = _utc(entry.expires_at)
    spent = grant.issued - grant.remaining
    unused = grant.remaining if expiry > now else 0
    details = {"source": _account(source), "grant": {"issued": grant.issued, "unused": unused, "spent": spent}}
    if isinstance(action, Reverse):
        return Prepared(source, -unused, expiry, details, entry)
    recipient = _recipient(db, action.account_id)
    if recipient.id == source.id or spent or expiry <= now or unused != grant.issued:
        _error(409, "grant_not_reassignable", grant=details["grant"])
    return Prepared(recipient, unused, expiry, details, entry)


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _confirmation(request: Request, actor_id: int, action: Action, timestamp: int, view: dict[str, Any]) -> str:
    digest = _fingerprint([actor_id, timestamp, action.model_dump(mode="json"), view])
    signature = hmac.new(request.app.state.billing_confirmation_secret, digest.encode(), hashlib.sha256).hexdigest()
    return f"{timestamp}.{signature}"


@router.post("/admin/preview")
def preview(
    action: Action, request: Request, db: Session = Depends(get_db), actor: User = Depends(_owner),
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    timestamp = int(now.timestamp())
    issued_at = datetime.fromtimestamp(timestamp, timezone.utc)
    view = _prepare(db, action, now, issued_at).view(db, now)
    return {**view, "confirmation_token": _confirmation(request, actor.id, action, timestamp, view)}


def _record(db: Session, entry: BillingEntry) -> BillingEntry:
    db.add(entry)
    db.flush()
    if entry.kind in {"gift", "top_up", "reassigned_in"}:
        db.add(BillingGrant(entry_id=entry.id, issued=entry.tokens, remaining=entry.tokens))
        db.flush()
    return entry


def _record_welcome_credit(db: Session, account_id: int, actor_id: int, now: datetime) -> BillingEntry:
    return _record(db, BillingEntry(
        kind="gift", account_id=account_id, actor_id=actor_id, tokens=WELCOME_CREDIT_TOKENS,
        campaign=WELCOME_CREDIT_CAMPAIGN, created_at=now, expires_at=None,
    ))


@contextmanager
def _owner_grant_write(db: Session) -> Iterator[None]:
    try:
        yield
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, detail={"code": "billing_write_conflict"}) from exc
    except OperationalError as exc:
        db.rollback()
        if getattr(exc.orig, "sqlstate", None) in {"55P03", "40001", "40P01"} or str(exc.orig) in {
            "database is locked", "database table is locked",
        }:
            raise HTTPException(409, detail={"code": "billing_write_conflict"}) from exc
        raise


@owner_grants_router.post("/admin/manual-grants")
def issue_manual_grant(
    payload: ManualGrant, db: Session = Depends(get_db), actor: User = Depends(_owner),
) -> dict[str, Any]:
    request_id = str(payload.request_id)
    fingerprint = _fingerprint(["manual_grant", payload.model_dump(mode="json")])
    with _owner_grant_write(db):
        _lock_accounts(db, actor.id, payload.account_id)
        _require_current_owner(db, actor.id)
        existing = db.get(BillingRequest, request_id)
        if existing is not None:
            if existing.actor_id != actor.id or existing.fingerprint != fingerprint:
                _error(409, "request_id_reused")
            return existing.response
        recipient = _recipient(db, payload.account_id)
        now = datetime.now(timezone.utc)
        entry = _record(db, BillingEntry(
            kind="gift", account_id=recipient.id, actor_id=actor.id, tokens=payload.tokens,
            campaign=f"{MANUAL_GRANT_PREFIX}{request_id}",
            created_at=now, expires_at=now + timedelta(days=payload.expiry_days),
        ))
        result = {
            "entry": _entry_view(entry, db.get(BillingGrant, entry.id), None, now, owner=True),
            "balance": _balance(db, recipient.id, now, manual_only=True),
        }
        db.add(BillingRequest(request_id=request_id, actor_id=actor.id, fingerprint=fingerprint, response=result))
        db.commit()
        return result


@owner_grants_router.post("/admin/accounts/{account_id}/welcome-credit")
def issue_welcome_credit(
    account_id: int, db: Session = Depends(get_db), actor: User = Depends(_owner),
) -> dict[str, Any]:
    with _owner_grant_write(db):
        _lock_accounts(db, actor.id, account_id)
        _require_current_owner(db, actor.id)
        recipient = _user(db, account_id)
        if not _eligible_for_welcome_credit(recipient):
            _error(409, "recipient_ineligible")
        now = datetime.now(timezone.utc)
        entry = _welcome_credit(db, recipient.id)
        if entry is None:
            entry = _record_welcome_credit(db, recipient.id, actor.id, now)
        decision = db.get(WelcomeCreditDecision, recipient.id)
        if decision is not None and decision.status in {"awaiting_verification", "pending"}:
            decision.status = "manual_granted"
            decision.decided_at = now
        result = {
            "entry": _entry_view(entry, db.get(BillingGrant, entry.id), None, now, owner=True),
            "balance": _balance(db, recipient.id, now, manual_only=True),
        }
        db.commit()
        return result


def _apply(db: Session, action: Action, prepared: Prepared, actor_id: int, now: datetime) -> BillingEntry:
    values = {"actor_id": actor_id, "created_at": now, "expires_at": prepared.expiry}
    recipient_id = prepared.recipient.id
    if isinstance(action, TopUp):
        return _record(db, BillingEntry(
            kind="top_up", account_id=recipient_id, tokens=prepared.tokens, pack_id=action.pack_id,
            payment_reference=action.payment_reference, provider=PROVIDER, provider_environment=PROVIDER_ENVIRONMENT,
            amount_centavos=action.amount_centavos, paid_at=action.paid_at, **values,
        ))
    if isinstance(action, Gift):
        return _record(db, BillingEntry(
            kind="gift", account_id=recipient_id, tokens=prepared.tokens, campaign=action.campaign, **values,
        ))
    source = prepared.source
    assert source is not None
    correction = _record(db, BillingEntry(
        kind="reversal" if isinstance(action, Reverse) else "reassigned_out",
        account_id=source.account_id, tokens=-abs(prepared.tokens), pack_id=source.pack_id,
        related_entry_id=source.id, reason=action.reason, **values,
    ))
    if isinstance(action, Reverse):
        return correction
    return _record(db, BillingEntry(
        kind="reassigned_in", account_id=recipient_id, tokens=prepared.tokens, pack_id=source.pack_id,
        related_entry_id=correction.id, reason=action.reason, **values,
    ))


@router.post("/admin/commit")
def commit(
    payload: Commit, request: Request, db: Session = Depends(get_db), actor: User = Depends(_owner),
) -> dict[str, Any]:
    action = payload.action
    request_id = str(payload.request_id)
    fingerprint = _fingerprint(payload.model_dump(mode="json"))
    try:
        accounts = [actor.id]
        if not isinstance(action, Reverse):
            accounts.append(action.account_id)
        if isinstance(action, (Reverse, Reassign)):
            accounts.append(_payment_entry(db, action.entry_id).account_id)
        _lock_accounts(db, *accounts)
        _require_current_owner(db, actor.id)
        existing = db.get(BillingRequest, request_id)
        if existing is not None:
            if existing.actor_id != actor.id or existing.fingerprint != fingerprint:
                _error(409, "request_id_reused")
            return existing.response
        now = datetime.now(timezone.utc)
        timestamp = int(payload.confirmation_token.split(".", 1)[0])
        age = int(now.timestamp()) - timestamp
        if not 0 <= age <= CONFIRMATION_SECONDS:
            _error(409, "confirmation_stale")
        issued_at = datetime.fromtimestamp(timestamp, timezone.utc)
        prepared = _prepare(db, action, now, issued_at)
        view = prepared.view(db, now)
        if not hmac.compare_digest(payload.confirmation_token, _confirmation(request, actor.id, action, timestamp, view)):
            _error(409, "confirmation_stale")
        if view["warning"] and not payload.acknowledge_repeat:
            _error(409, "similar_top_up_requires_acknowledgment", warning=view["warning"])
        entry = _apply(db, action, prepared, actor.id, now)
        result = {
            "entry": _entry_view(entry, db.get(BillingGrant, entry.id), None, now, owner=True),
            "balance": _balance(db, prepared.recipient.id, now),
        }
        db.add(BillingRequest(request_id=request_id, actor_id=actor.id, fingerprint=fingerprint, response=result))
        db.commit()
        return result
    except HTTPException:
        db.rollback()
        raise
    except (IntegrityError, OperationalError) as exc:
        db.rollback()
        raise HTTPException(409, detail={"code": "billing_write_conflict"}) from exc
