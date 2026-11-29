"""Add a local, opt-in credit transaction around explicitly priced routes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Coroutine
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import HTTPException, Request, Response
from fastapi.routing import APIRoute
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from backend.api.deps import get_current_user, own_analysis, user_rate_limit
from backend.db.credits import (
    PRICES,
    CreditBusy,
    CreditSession,
    InsufficientCredits,
    lock_account,
    record_capture,
    replay_body,
    reserve_credits,
)
from backend.db.models import CreditAction

# Each entry is a POST. Preview/compatibility, evidence replay and diagnostics
# keep their existing limits and access. Plan confirmation does not settle twice.
PAID_ROUTES = {
    "/optimize": "generate_plans",
    "/optimize/batch": "generate_plans",
    "/simulation/des": "run_current",
    "/simulation/des/trace": "run_current",
    "/simulation/validate": "run_checks",
    "/analyses/{analysis_id}/workflow/optimize/separate": "generate_plans",
    "/analyses/{analysis_id}/workflow/optimize/separate/breaks": "generate_plans",
    "/analyses/{analysis_id}/workflow/optimize/separate/supervisor/preview": "generate_plans",
    "/analyses/{analysis_id}/workflow/simulation/des": "run_suggested",
    "/analyses/{analysis_id}/workflow/simulation/des/current": "run_current",
    "/analyses/{analysis_id}/workflow/simulation/des/selected": "run_suggested",
    "/analyses/{analysis_id}/shared-named/runs": "run_current",
    "/analyses/{analysis_id}/workflow/decision": "run_checks",
    "/analyses/{analysis_id}/workflow/decision/selected": "run_checks",
}
CONTINUOUS_RUN = "/analyses/{analysis_id}/continuous/runs"
_limit_credit_compute = user_rate_limit("compute")


def require_idempotency_key(request: Request) -> str:
    raw = request.headers.get("Idempotency-Key", "")
    try:
        key = str(UUID(raw))
    except ValueError:
        key = ""
    if not key or len(raw) != 36 or key != raw.lower():
        raise HTTPException(status_code=422, detail={"code": "credit_idempotency_key_required"})
    return key


def request_fingerprint(request: Request, body: bytes) -> str:
    digest = hashlib.sha256()
    for part in (request.url.path.encode(), request.scope["query_string"], body):
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    return digest.hexdigest()


def stored_response(db: Session, user_id: int, key: str, fingerprint: str) -> Response | None:
    action = db.get(CreditAction, (user_id, key))
    if action is None:
        return None
    if action.fingerprint != fingerprint:
        raise HTTPException(status_code=409, detail={"code": "credit_idempotency_conflict"})
    return Response(replay_body(action), status_code=action.status_code, media_type="application/json")


def _continuous_price(body: bytes) -> str:
    try:
        decoded = json.loads(body)
    except (ValueError, UnicodeError):
        decoded = None
    return "run_current" if isinstance(decoded, dict) and decoded.get("plan") == "current" else "run_suggested"


def _successful_result(response: Response, *, requires_persistence: bool) -> bool:
    if not 200 <= response.status_code < 300:
        return False
    if requires_persistence:
        return json.loads(bytes(response.body)).get("persisted") is True
    return True


def _credit_busy() -> HTTPException:
    return HTTPException(status_code=409, detail={"code": "credit_request_in_progress"})


class CreditRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        price = PAID_ROUTES.get(self.path)
        if self.methods is None or "POST" not in self.methods or (price is None and self.path != CONTINUOUS_RUN):
            return handler
        requires_persistence = self.path.endswith(("/workflow/decision", "/workflow/decision/selected"))

        async def run_with_credits(request: Request) -> Response:
            if not request.app.state.settings.local_credits:
                return await handler(request)
            body = await request.body()
            action = price or _continuous_price(body)
            db: CreditSession = request.app.state.credit_session_factory()
            try:
                user = await run_in_threadpool(get_current_user, request, db)
                if user.email_verified_at is None:
                    raise HTTPException(status_code=403, detail={"code": "verified_email_required"})
                await run_in_threadpool(_limit_credit_compute, request, user)
                request.state.credit_compute_limited = True
                key = require_idempotency_key(request)
                fingerprint = request_fingerprint(request, body)
                await run_in_threadpool(lock_account, db, user.id)
                if "analysis_id" in request.path_params:
                    try:
                        analysis_id = int(request.path_params["analysis_id"])
                    except ValueError:
                        return await handler(request)
                    await run_in_threadpool(own_analysis, db, user, analysis_id)
                cached = await run_in_threadpool(stored_response, db, user.id, key, fingerprint)
                if cached is not None:
                    return cached
                now = datetime.now(timezone.utc)
                allocation = await run_in_threadpool(reserve_credits, db, user, now, PRICES[action])
                request.state.credit_db = db
                request.state.credit_user = user
                db.defer_commit = True
                response = await handler(request)
                if _successful_result(response, requires_persistence=requires_persistence):
                    await run_in_threadpool(
                        record_capture, db, user.id, key, fingerprint, action,
                        allocation, response.status_code, bytes(response.body), now,
                    )
                    db.defer_commit = False
                    await run_in_threadpool(db.commit)
                return response
            except InsufficientCredits as exc:
                raise HTTPException(status_code=402, detail={
                    "code": "insufficient_credits",
                    "required_credits": exc.required,
                    "available_credits": exc.available,
                }) from exc
            except CreditBusy as exc:
                raise _credit_busy() from exc
            except OperationalError as exc:
                # SQLite's one writer may also block the session's last-seen touch.
                if str(exc.orig) in {"database is locked", "database table is locked"}:
                    raise _credit_busy() from exc
                raise
            finally:
                request.state.credit_db = None
                request.state.credit_user = None
                await run_in_threadpool(db.close)

        return run_with_credits
