"""Authenticated credit snapshots and simulated grants for enabled local apps."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from backend.api.credit_gate import request_fingerprint, require_idempotency_key, stored_response
from backend.api.deps import get_current_user, user_rate_limit
from backend.db.credits import (
    GRANT_INTERVAL,
    TEST_GRANTS,
    CreditBusy,
    credit_snapshot,
    ensure_trial,
    has_active_monthly,
    lock_account,
    record_capture,
)
from backend.db.models import CreditGrant, User
from backend.db.session import get_db

router = APIRouter(prefix="/billing", tags=["local-credits"])


class TestGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["top_up", "monthly"]


@router.get("/credits")
def get_credits(
    response: Response, db: Session = Depends(get_db), user: User = Depends(get_current_user),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    return credit_snapshot(db, user, datetime.now(timezone.utc))


@router.post("/test-grants", dependencies=[Depends(user_rate_limit("compute"))])
def create_test_grant(
    payload: TestGrantRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    if request.app.state.settings.gcash_mode != "off":
        raise HTTPException(status_code=404, detail={"code": "manual_test_grants_disabled"})
    if user.email_verified_at is None:
        raise HTTPException(status_code=403, detail={"code": "verified_email_required"})
    key = require_idempotency_key(request)
    fingerprint = request_fingerprint(request, payload.model_dump_json().encode())
    try:
        lock_account(db, user.id)
    except CreditBusy as exc:
        raise HTTPException(status_code=409, detail={"code": "credit_request_in_progress"}) from exc
    cached = stored_response(db, user.id, key, fingerprint)
    if cached is not None:
        return cached
    now = datetime.now(timezone.utc)
    if payload.kind == "monthly" and has_active_monthly(db, user.id, now):
        raise HTTPException(status_code=409, detail={"code": "monthly_grant_already_active"})
    ensure_trial(db, user, now)
    amount = TEST_GRANTS[payload.kind]
    db.add(CreditGrant(
        user_id=user.id, kind=payload.kind, amount=amount, remaining=amount,
        expires_at=now + GRANT_INTERVAL, created_at=now,
    ))
    db.flush()
    response = JSONResponse(credit_snapshot(db, user, now))
    record_capture(db, user.id, key, fingerprint, "test_grant", [], response.status_code, bytes(response.body), now)
    db.commit()
    return response
