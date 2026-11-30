"""Seven-day Trash for Manage Data, using the original workspace records."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ColumnElement, String, cast, delete, exists, func, or_, select, text, update
from sqlalchemy.orm import Session, aliased

from backend.api.deps import require_role
from backend.db.models import AnalysisProject, Dataset, Job, Scenario, TrashReceipt, User, new_generation
from backend.db.session import get_db

router = APIRouter(prefix="/admin/trash", tags=["admin"])
logger = logging.getLogger("novaq.api")
INCLUDE_TRASH = {"novaq_include_trash": True}


class TrashRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    receipt: str = Field(pattern=r"^[0-9a-f]{32}$")


def checked_time(db: Session) -> datetime:
    # PostgreSQL's CURRENT_TIMESTAMP is fixed at transaction start, before any lock wait.
    if db.get_bind().dialect.name == "postgresql":
        return db.execute(select(func.clock_timestamp())).scalar_one()
    return datetime.now(timezone.utc)


def expires_at(entry: TrashReceipt) -> datetime:
    value = entry.expires_at
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def new_receipt(db: Session, kind: str, owner_id: int, target_id: int, generation: str) -> TrashReceipt:
    entry = TrashReceipt(
        receipt=new_generation(), kind=kind, owner_id=owner_id, target_id=target_id,
        target_generation=generation, expires_at=checked_time(db) + timedelta(days=7),
    )
    db.add(entry)
    return entry


def analysis_jobs(analysis_id: int):
    return cast(Job.params_json["analysis_id"].as_string(), String) == str(analysis_id)


def dataset_referenced() -> ColumnElement[bool]:
    return or_(
        exists().where(Scenario.dataset_id == Dataset.id),
        exists().where(or_(
            cast(Job.params_json["dataset_id"].as_string(), String) == cast(Dataset.id, String),
            Job.params_json["dataset_generation"].as_string() == Dataset.generation,
        )),
    )


def verify_analysis_graph(db: Session, analysis_id: int, owner_id: int) -> None:
    """Reject references outside the owned analysis, including retained rows."""
    datasets = select(Dataset.id).where(Dataset.analysis_id == analysis_id)
    scenarios = select(Scenario.id).where(Scenario.analysis_id == analysis_id)
    job_analysis = cast(Job.params_json["analysis_id"].as_string(), String)
    external_job = or_(Job.user_id != owner_id, job_analysis.is_distinct_from(str(analysis_id)))
    owned_job = aliased(Job)
    owned_job_ids = select(cast(owned_job.id, String)).where(
        owned_job.user_id == owner_id,
        cast(owned_job.params_json["analysis_id"].as_string(), String) == str(analysis_id),
    )
    job_evidence = [
        cast(Job.params_json[key].as_string(), String).in_(owned_job_ids)
        for key in ("des_job_id", "mc_job_id", "validation_job_id")
    ] + [
        cast(Job.result_json[("evidence_ids", key)].as_string(), String).in_(owned_job_ids)
        for key in ("selection", "des", "mc", "validation")
    ]
    probes = (
        datasets.where(Dataset.user_id != owner_id),
        scenarios.where(Scenario.user_id != owner_id),
        select(Scenario.id).where(
            Scenario.dataset_id.in_(datasets), Scenario.analysis_id.is_distinct_from(analysis_id)
        ),
        select(Job.id).where(
            external_job,
            or_(
                job_analysis == str(analysis_id),
                cast(Job.params_json["dataset_id"].as_string(), String).in_(
                    datasets.with_only_columns(cast(Dataset.id, String))
                ),
                Job.params_json["dataset_generation"].as_string().in_(datasets.with_only_columns(Dataset.generation)),
                cast(Job.params_json["scenario_id"].as_string(), String).in_(
                    scenarios.with_only_columns(cast(Scenario.id, String))
                ),
                *job_evidence,
            ),
        ),
    )
    if any(db.scalar(query.limit(1), execution_options=INCLUDE_TRASH) is not None for query in probes):
        raise HTTPException(status_code=409, detail={"code": "analysis_data_in_use"})


def _entry(db: Session, receipt: str) -> TrashReceipt:
    entry = db.get(TrashReceipt, receipt)
    if entry is None:
        raise HTTPException(status_code=404, detail="Deletion receipt not found.")
    return entry


def _target(db: Session, entry: TrashReceipt, *, lock: bool = False) -> AnalysisProject | Dataset:
    target: AnalysisProject | Dataset | None
    if entry.kind == "analysis":
        target = db.get(AnalysisProject, entry.target_id, execution_options=INCLUDE_TRASH)
    elif entry.kind == "dataset":
        target = db.get(Dataset, entry.target_id, execution_options=INCLUDE_TRASH)
    else:
        target = None
    if (
        target is None or target.user_id != entry.owner_id or target.generation != entry.target_generation
        or target.trash_receipt != entry.receipt
    ):
        raise HTTPException(status_code=404, detail="Deletion receipt not found.")
    if not lock:
        return target
    if isinstance(target, Dataset) and target.analysis_id is not None:
        _lock_parent(db, target)
    model = type(target)
    values: dict[str, Any] = {"trash_receipt": model.trash_receipt}
    if isinstance(target, AnalysisProject):
        values["updated_at"] = AnalysisProject.updated_at
    locked = db.scalar(
        update(model)
        .where(
            model.id == target.id, model.user_id == entry.owner_id,
            model.generation == entry.target_generation, model.trash_receipt == entry.receipt,
        )
        .values(**values)
        .returning(model.id)
        .execution_options(synchronize_session=False)
    )
    if locked is None:
        raise HTTPException(status_code=404, detail="Deletion receipt not found.")
    return target


def _lock_parent(db: Session, dataset: Dataset) -> None:
    locked = db.scalar(
        update(AnalysisProject)
        .where(AnalysisProject.id == dataset.analysis_id, AnalysisProject.user_id == dataset.user_id)
        .values(updated_at=AnalysisProject.updated_at)
        .returning(AnalysisProject.id)
        .execution_options(synchronize_session=False)
    )
    if locked is None:
        raise HTTPException(status_code=409, detail={"code": "trash_parent_unavailable"})


@router.post("/lookup")
def lookup_trash(
    payload: TrashRequest, response: Response,
    db: Session = Depends(get_db), _admin: User = Depends(require_role("admin")),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    entry = _entry(db, payload.receipt)
    if expires_at(entry) <= checked_time(db):
        raise HTTPException(status_code=410, detail="The restore deadline has passed.")
    target = _target(db, entry)
    owner = db.get(User, entry.owner_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="Deletion receipt not found.")
    counts = {"dataset_count": 1, "scenario_count": 0, "job_count": 0}
    if isinstance(target, AnalysisProject):
        counts = {
            "dataset_count": db.scalar(select(func.count(Dataset.id)).where(
                Dataset.analysis_id == target.id, Dataset.trash_receipt.is_(None), Dataset.user_id == owner.id,
            ), execution_options=INCLUDE_TRASH) or 0,
            "scenario_count": db.scalar(select(func.count(Scenario.id)).where(
                Scenario.analysis_id == target.id, Scenario.user_id == owner.id,
            ), execution_options=INCLUDE_TRASH) or 0,
            "job_count": db.scalar(select(func.count(Job.id)).where(
                analysis_jobs(target.id), Job.user_id == owner.id,
            ), execution_options=INCLUDE_TRASH) or 0,
        }
    return {
        "receipt": entry.receipt, "kind": entry.kind,
        "name": target.source_filename if isinstance(target, Dataset) else target.name,
        "owner_email": owner.email, "expires_at": expires_at(entry).isoformat(), **counts,
    }


@router.post("/restore", status_code=204)
def restore_trash(
    payload: TrashRequest, db: Session = Depends(get_db), _admin: User = Depends(require_role("admin"))
) -> Response:
    entry = _entry(db, payload.receipt)
    target = _target(db, entry, lock=True)
    if expires_at(entry) <= checked_time(db):
        raise HTTPException(status_code=410, detail="The restore deadline has passed.")
    if isinstance(target, Dataset) and target.analysis_id is not None:
        parent_trashed = db.scalar(
            select(AnalysisProject.trash_receipt).where(AnalysisProject.id == target.analysis_id),
            execution_options=INCLUDE_TRASH,
        )
        if parent_trashed is not None:
            raise HTTPException(status_code=409, detail={"code": "trash_parent_unavailable"})
    model = type(target)
    values: dict[str, Any] = {"trash_receipt": None, "trash_version": model.trash_version + 1}
    if isinstance(target, AnalysisProject):
        values["updated_at"] = AnalysisProject.updated_at
    db.execute(update(model).where(model.id == target.id).values(**values))
    db.delete(entry)
    db.commit()
    return Response(status_code=204)


def purge_expired_trash(db: Session, *, limit: int = 25) -> tuple[int, int]:
    """Purge a bounded batch. Each receipt is an independent retryable transaction."""
    _limit_purge_transaction(db)
    now = checked_time(db)
    receipts = db.scalars(
        select(TrashReceipt.receipt).where(
            TrashReceipt.expires_at <= now, or_(TrashReceipt.retry_at.is_(None), TrashReceipt.retry_at <= now),
        )
        .order_by(TrashReceipt.expires_at, TrashReceipt.receipt).limit(limit)
    ).all()
    db.rollback()
    purged = failed = 0
    for receipt in receipts:
        try:
            _limit_purge_transaction(db)
            entry = _entry(db, receipt)
            target = _target(db, entry, lock=True)
            if expires_at(entry) > checked_time(db):
                db.rollback()
                continue
            if isinstance(target, AnalysisProject):
                _purge_analysis(db, target)
            else:
                _verify_dataset_unreferenced(db, target)
                db.execute(delete(Dataset).where(Dataset.id == target.id))
            db.delete(entry)
            db.commit()
            purged += 1
        except HTTPException as exc:
            db.rollback()
            if _defer_purge(db, receipt):
                failed += 1
                logger.warning("event=trash_purge_deferred status=%s", exc.status_code)
        except Exception as exc:
            db.rollback()
            _defer_purge(db, receipt)
            failed += 1
            logger.error("event=trash_purge_failed error_type=%s", type(exc).__name__)
    return purged, failed


def _limit_purge_transaction(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET LOCAL lock_timeout = '2000ms'"))
        db.execute(text("SET LOCAL statement_timeout = '15000ms'"))


def _defer_purge(db: Session, receipt: str) -> bool:
    _limit_purge_transaction(db)
    changed = db.scalar(update(TrashReceipt).where(TrashReceipt.receipt == receipt)
                        .values(retry_at=checked_time(db) + timedelta(minutes=15))
                        .returning(TrashReceipt.receipt))
    db.commit()
    return changed is not None


def _verify_dataset_unreferenced(db: Session, dataset: Dataset) -> None:
    query = select(Dataset.id).where(Dataset.id == dataset.id, dataset_referenced())
    if db.scalar(query, execution_options=INCLUDE_TRASH) is not None:
        raise HTTPException(status_code=409, detail={"code": "dataset_in_use"})


def _purge_analysis(db: Session, target: AnalysisProject) -> None:
    verify_analysis_graph(db, target.id, target.user_id)
    uploads = select(Dataset.trash_receipt).where(Dataset.analysis_id == target.id)
    if db.scalar(select(TrashReceipt.receipt).where(
        TrashReceipt.receipt.in_(uploads), TrashReceipt.expires_at > checked_time(db),
    ).limit(1)) is not None:
        raise HTTPException(status_code=409, detail={"code": "trash_child_unexpired"})
    db.execute(delete(TrashReceipt).where(
        TrashReceipt.kind == "dataset", TrashReceipt.owner_id == target.user_id,
        TrashReceipt.receipt.in_(uploads),
    ))
    db.execute(delete(Job).where(Job.user_id == target.user_id, analysis_jobs(target.id)))
    db.execute(delete(Scenario).where(Scenario.user_id == target.user_id, Scenario.analysis_id == target.id))
    db.execute(delete(Dataset).where(Dataset.user_id == target.user_id, Dataset.analysis_id == target.id))
    db.execute(delete(AnalysisProject).where(AnalysisProject.id == target.id, AnalysisProject.user_id == target.user_id))
