"""Settle explicitly priced local workflow actions without changing their computations."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Coroutine
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import HTTPException, Request, Response
from fastapi.routing import APIRoute
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, aliased
from starlette.concurrency import run_in_threadpool

from backend.api.analysis_writes import lock_existing_analysis
from backend.api.billing import ACTION_PRICES, _error, _lock_accounts, _user
from backend.api.current_dataset import resolve_current_dataset
from backend.api.deps import get_current_user
from backend.db.billing_models import BillingEntry, BillingGrant, BillingSpend
from backend.db.models import AnalysisProject, Dataset, Job, Scenario
from backend.db.workspace_session import WorkspaceSession

CONTINUOUS_RUN = "/analyses/{analysis_id}/continuous/runs"
RECOMPUTABLE_ROUTES = frozenset({
    "/optimize/batch",
    "/analyses/{analysis_id}/workflow/optimize/separate",
    "/analyses/{analysis_id}/workflow/optimize/separate/supervisor/preview",
})
PAID_ROUTES = {
    **dict.fromkeys(RECOMPUTABLE_ROUTES, "generate_plans"),
    "/analyses/{analysis_id}/workflow/simulation/des": "run_suggested",
    "/analyses/{analysis_id}/workflow/simulation/des/current": "run_current",
    "/analyses/{analysis_id}/workflow/simulation/des/selected": "run_suggested",
    "/analyses/{analysis_id}/workflow/decision": "run_checks",
    "/analyses/{analysis_id}/workflow/decision/selected": "run_checks",
}


class BillingWorkspaceSession(WorkspaceSession):
    """Flush a priced handler's writes until its successful result can settle."""

    defer_commit = False

    def commit(self) -> None:
        if self.defer_commit:
            self.flush()
        else:
            super().commit()


def _request_id(request: Request) -> str:
    supplied = request.headers.get("Idempotency-Key", "")
    try:
        key = str(UUID(supplied))
    except ValueError:
        _error(422, "credit_idempotency_key_required")
    if key != supplied.lower():
        _error(422, "credit_idempotency_key_required")
    return key


def _fingerprint(request: Request, body: bytes, context: bytes) -> str:
    digest = hashlib.sha256()
    for piece in (request.url.path.encode(), request.scope["query_string"], body, context):
        digest.update(len(piece).to_bytes(8, "big"))
        digest.update(piece)
    return digest.hexdigest()


def _workspace_context(db: Session, analysis: AnalysisProject, action: str) -> bytes:
    datasets = db.execute(
        select(Dataset.id, Dataset.generation)
        .where(Dataset.user_id == analysis.user_id, Dataset.analysis_id == analysis.id, Dataset.purpose == "planning")
        .order_by(Dataset.id)
    ).all()
    scenarios = db.execute(
        select(Scenario.id, Scenario.generation, Scenario.dataset_id, Scenario.dataset_generation)
        .where(Scenario.user_id == analysis.user_id, Scenario.analysis_id == analysis.id)
        .order_by(Scenario.id)
    ).all()
    input_jobs = ["workflow_selection"]
    if action == "run_checks":
        input_jobs.extend(("workflow_des", "workflow_mc", "workflow_validation", "shared_continuous_preview"))
    evidence = db.execute(
        select(Job.kind, func.max(Job.id))
        .where(
            Job.user_id == analysis.user_id, Job.status == "completed",
            Job.params_json["analysis_id"].as_integer() == analysis.id, Job.kind.in_(input_jobs),
        )
        .group_by(Job.kind)
        .order_by(Job.kind)
    ).all()
    return json.dumps(
        [
            analysis.generation, analysis.queue_setup_json, analysis.setup_status,
            analysis.shared_closing_policy, analysis.shared_arrival_allowance_minutes,
            analysis.trash_version, analysis.archived_at.isoformat() if analysis.archived_at else None,
            [tuple(row) for row in datasets], [tuple(row) for row in scenarios], [tuple(row) for row in evidence],
        ],
        sort_keys=True,
    ).encode()


def _optimizer_dataset_context(db: Session, analysis: AnalysisProject, body: bytes) -> bytes:
    # The same request field chooses the dataset in both workspace optimizer routes.
    from backend.api.workflow import SeparateOptimizeRequest

    try:
        payload = SeparateOptimizeRequest.model_validate_json(body)
    except ValidationError:
        return b""
    current = resolve_current_dataset(db, owner_id=analysis.user_id, analysis_id=analysis.id)
    dataset = db.get(Dataset, payload.dataset_id) if payload.dataset_id is not None else current.dataset
    if dataset is None or dataset.user_id != analysis.user_id or dataset.analysis_id != analysis.id:
        return b""
    return json.dumps([
        current.dataset_id, dataset.id, dataset.generation, dataset.trash_version, dataset.purpose,
        dataset.row_count, dataset.normalized_json, dataset.validation_report_json,
    ], sort_keys=True).encode()


def _continuous_action(body: bytes) -> str | None:
    try:
        value = json.loads(body)
    except (ValueError, UnicodeError):
        return None
    plan = value.get("plan") if isinstance(value, dict) else None
    if plan == "current":
        return "run_current"
    if plan == "suggested":
        return "run_suggested"
    return None


def _reserve(db: Session, account_id: int, now: datetime, tokens: int) -> list[dict[str, int]]:
    correction = aliased(BillingEntry)
    grants = db.scalars(
        select(BillingGrant)
        .join(BillingEntry, BillingEntry.id == BillingGrant.entry_id)
        .outerjoin(correction, correction.related_entry_id == BillingEntry.id)
        .where(
            BillingEntry.account_id == account_id, BillingEntry.expires_at > now,
            correction.id.is_(None), BillingGrant.remaining > 0,
        )
        .order_by(BillingEntry.expires_at, BillingGrant.entry_id)
    ).all()
    available = sum(grant.remaining for grant in grants)
    if available < tokens:
        _error(402, "insufficient_credits", required_credits=tokens, available_credits=available)
    allocated = []
    remaining = tokens
    for grant in grants:
        claimed = min(remaining, grant.remaining)
        allocated.append({"grant_id": grant.entry_id, "tokens": claimed})
        remaining -= claimed
        if remaining == 0:
            break
    return allocated


def _settle(
    db: BillingWorkspaceSession, account_id: int, action: str, now: datetime, request_id: str,
    fingerprint: str, allocation: list[dict[str, int]],
) -> None:
    for item in allocation:
        grant = db.get(BillingGrant, item["grant_id"])
        assert grant is not None  # It was selected under the same account lock.
        grant.remaining -= item["tokens"]
    db.flush()
    entry = BillingEntry(
        kind="usage", action=action, account_id=account_id, actor_id=account_id,
        tokens=-ACTION_PRICES[action], created_at=now, expires_at=now,
    )
    db.add(entry)
    db.flush()
    db.add(BillingSpend(
        account_id=account_id, request_id=request_id, entry_id=entry.id, fingerprint=fingerprint,
        allocation=allocation,
    ))
    db.defer_commit = False
    db.commit()


class BillingRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        fixed_action = PAID_ROUTES.get(self.path)
        continuous = self.path == CONTINUOUS_RUN
        recomputable = self.path in RECOMPUTABLE_ROUTES
        if self.methods is None or "POST" not in self.methods or (fixed_action is None and not continuous):
            return handler

        async def run_priced_action(request: Request) -> Response:
            if not request.app.state.settings.local_billing_enabled:
                return await handler(request)
            body = await request.body()
            action = fixed_action or _continuous_action(body)
            if action is None:
                return await handler(request)
            raw_analysis_id = request.path_params.get("analysis_id")
            try:
                analysis_id = int(raw_analysis_id) if raw_analysis_id is not None else None
            except (ValueError, TypeError):
                return await handler(request)
            db: BillingWorkspaceSession = request.app.state.billing_session_factory()
            try:
                user = await run_in_threadpool(get_current_user, request, db)
                request_id = _request_id(request)
                await run_in_threadpool(_lock_accounts, db, user.id)
                user = await run_in_threadpool(_user, db, user.id)
                if not user.active or user.email_verified_at is None:
                    _error(403, "verified_email_required")
                context = b""
                if analysis_id is not None:
                    # Analyses imports the optimization router, which installs this route class.
                    from backend.api.analyses import own_analysis

                    analysis = await run_in_threadpool(own_analysis, db, user, analysis_id)
                    if recomputable:
                        # Serialize with workspace edits so the check and recompute see the same inputs.
                        await run_in_threadpool(lock_existing_analysis, db, analysis, user.id)
                        await run_in_threadpool(db.refresh, analysis)
                    context = await run_in_threadpool(_workspace_context, db, analysis, action)
                    if recomputable:
                        dataset_context = await run_in_threadpool(_optimizer_dataset_context, db, analysis, body)
                        context = hashlib.sha256(context).digest() + hashlib.sha256(dataset_context).digest()
                fingerprint = _fingerprint(request, body, context)
                settled = await run_in_threadpool(db.get, BillingSpend, (user.id, request_id))
                if settled is not None:
                    if settled.fingerprint != fingerprint:
                        _error(409, "credit_idempotency_conflict")
                    if not recomputable:
                        # Saved workspace results follow their own retention and Trash lifecycle.
                        _error(409, "credit_already_settled")
                now = datetime.now(timezone.utc)
                allocation = None
                if settled is None:
                    allocation = await run_in_threadpool(_reserve, db, user.id, now, ACTION_PRICES[action])
                request.state.billing_db = db
                db.defer_commit = True
                response = await handler(request)
                response.headers["Cache-Control"] = "private, no-store"
                if allocation is None or not 200 <= response.status_code < 300:
                    return response
                if action == "run_checks":
                    result = json.loads(bytes(response.body))
                    if result.get("persisted") is not True:
                        return response
                    if result["decision"].get("missing_evidence") or result["decision"].get("status") == "insufficient_evidence":
                        db.defer_commit = False
                        await run_in_threadpool(db.commit)
                        return response
                await run_in_threadpool(_settle, db, user.id, action, now, request_id, fingerprint, allocation)
                return response
            except IntegrityError as exc:
                raise HTTPException(409, detail={"code": "billing_write_conflict"}) from exc
            except OperationalError as exc:
                if getattr(exc.orig, "sqlstate", None) in {"55P03", "40001", "40P01"} or str(exc.orig) in {
                    "database is locked", "database table is locked",
                }:
                    raise HTTPException(409, detail={"code": "billing_write_conflict"}) from exc
                raise
            finally:
                request.state.billing_db = None
                await run_in_threadpool(db.close)

        return run_priced_action
